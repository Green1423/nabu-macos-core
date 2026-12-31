// SPDX-License-Identifier: MIT
//
// HakiOS Metal userland transport for the nabu AGXAccelerator NativeAdreno
// kernel ABI v2 (gpu/upstream/Adreno6xx/NativeAdrenoABI.h).
//
// HakiOS' metal core (gpu.cpp, command.cpp, ...) speaks an msm-style request
// interface.  This file implements that interface with the fixed in-band
// NativeAdreno methods: BO allocation/mapping/import, queues, submissions and
// fence waits.  It deliberately does not use the legacy HakiosGPU IOKit class.
#include "hakios-metal/gpu.hpp"
#include "hakios-metal/device_profile.hpp"
#include "NativeAdrenoABI.h"

#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOSurface/IOSurface.h>
#include <mach/mach.h>
#include <mach/mach_time.h>

#include <cerrno>
#include <cinttypes>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <iterator>
#include <map>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

namespace hakios::metal {
namespace {

constexpr uint32_t kTunnelMagic = 0x4e544e4c;   // 'NTNL'
constexpr uint32_t kPluginOpenType = 0x4147;
constexpr uint64_t kIovaAlign = 0x4000;        // HakiOS Adreno BO granularity (16 KiB)
constexpr uint64_t kPageAlign = 0x1000;

// The m2v driver's stream marker (AGXAccelerator open types 0x41477xxx) is
// consumed before any normal user-client admission and reaches IOLog.  Use it
// for the few transport milestones the kernel log can retain after a failed
// WindowServer start.  A marker open is deliberately fire-and-forget.
void kernelLogText(const char* text)
{
    io_service_t service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AGXAccelerator"));
    if (!service) return;
    auto mark = [service](uint32_t value) {
        io_connect_t connection = 0;
        if (IOServiceOpen(service, mach_task_self(), 0x41470000u | value, &connection) == KERN_SUCCESS && connection) {
            IOServiceClose(connection);
        }
    };
    mark(0x7fff);
    unsigned count = 0;
    for (const unsigned char* at = reinterpret_cast<const unsigned char*>(text); at && *at && count < 180; ++at, ++count) {
        const unsigned char ch = (*at >= 32 && *at < 127) ? *at : '?';
        mark(0x7000u | ch);
    }
    mark(0x7fff);
    IOObjectRelease(service);
}

void kernelLogFormat(const char* format, ...)
{
    char text[220];
    va_list args;
    va_start(args, format);
    std::vsnprintf(text, sizeof text, format, args);
    va_end(args);
    kernelLogText(text);
}

int posixError(kern_return_t result)
{
    switch (result) {
    case KERN_SUCCESS: return 0;
    case kIOReturnNoMemory:
    case kIOReturnNoResources:
    case kIOReturnNoSpace: return ENOMEM;
    case kIOReturnBadArgument: return EINVAL;
    case kIOReturnTimeout: return ETIMEDOUT;
    case kIOReturnBusy: return EBUSY;
    case kIOReturnNotFound: return ENOENT;
    case kIOReturnUnsupported: return ENOTSUP;
    case kIOReturnNotPermitted: return EACCES;
    default: return EIO;
    }
}

void setWhy(std::string* why, const char* text)
{
    if (why) *why = text;
}

void setWhy(std::string* why, const char* text, uint64_t value)
{
    if (!why) return;
    char buffer[256];
    std::snprintf(buffer, sizeof buffer, "%s (0x%" PRIx64 ")", text, value);
    *why = buffer;
}

class NativeApi {
public:
    NativeApi() = default;
    NativeApi(const NativeApi&) = delete;
    NativeApi& operator=(const NativeApi&) = delete;
    ~NativeApi()
    {
        if (port_) IOServiceClose(port_);
    }

    bool open(std::string* why)
    {
        io_service_t service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AGXAccelerator"));
        if (!service) {
            setWhy(why, "AGXAccelerator is not published (nabu-gpu=1 / GPU bring-up failed)");
            return false;
        }
        kern_return_t result = IOServiceOpen(service, mach_task_self(), kPluginOpenType, &port_);
        IOObjectRelease(service);
        if (result != KERN_SUCCESS) {
            port_ = 0;
            setWhy(why, "IOServiceOpen(AGXAccelerator, 0x4147) failed", uint64_t(uint32_t(result)));
            return false;
        }
        const uint32_t probe[2] = {kTunnelMagic, 0xffffffffu};
        bool found = false;
        for (uint32_t selector = 0; selector < 256; ++selector) {
            if (IOConnectCallStructMethod(port_, selector, probe, sizeof probe, nullptr, nullptr) == KERN_SUCCESS) {
                selector_ = int32_t(selector);
                found = true;
                break;
            }
        }
        if (!found) {
            setWhy(why, "AGXAccelerator admitted no ABI v2 selector (sandbox refused the tunnel)");
            IOServiceClose(port_);
            port_ = 0;
            return false;
        }
        if (mach_timebase_info(&timebase_) != KERN_SUCCESS || !timebase_.numer || !timebase_.denom) {
            setWhy(why, "mach_timebase_info failed");
            IOServiceClose(port_);
            port_ = 0;
            return false;
        }
        return true;
    }

    io_connect_t port() const { return port_; }

    int call(uint32_t method, const void* input, size_t inputBytes, void* output, size_t outputBytes) const
    {
        uint8_t packet[4096];
        uint8_t reply[256];
        if (inputBytes > sizeof(packet) - 8 || outputBytes > sizeof(reply) ||
            (inputBytes && !input) || (outputBytes && !output)) return EINVAL;
        const uint32_t header[2] = {kTunnelMagic, method};
        std::memcpy(packet, header, 8);
        if (inputBytes) std::memcpy(packet + 8, input, inputBytes);
        size_t copied = outputBytes;
        kern_return_t result = IOConnectCallStructMethod(port_, uint32_t(selector_), packet, inputBytes + 8,
                                                        outputBytes ? reply : nullptr,
                                                        outputBytes ? &copied : nullptr);
        if (result != KERN_SUCCESS) return posixError(result);
        if (outputBytes) {
            if (copied != outputBytes) return EIO;
            std::memcpy(output, reply, outputBytes);
        }
        return 0;
    }

    int64_t nowNs() const
    {
        const uint64_t ticks = mach_continuous_time();
        return int64_t((__uint128_t(ticks) * timebase_.numer) / timebase_.denom);
    }

private:
    io_connect_t port_ = 0;
    int32_t selector_ = -1;
    mach_timebase_info_data_t timebase_{};
};

uint64_t roundUp(uint64_t value, uint64_t alignment)
{
    return (value + alignment - 1) & ~(alignment - 1);
}

uint64_t timeoutNs(const MsmTimespec& timeout)
{
    if (timeout.seconds < 0 || timeout.nanoseconds < 0 || timeout.nanoseconds >= 1000000000) return UINT64_MAX;
    const uint64_t seconds = uint64_t(timeout.seconds);
    if (seconds > UINT64_MAX / 1000000000ull) return UINT64_MAX;
    const uint64_t value = seconds * 1000000000ull + uint64_t(timeout.nanoseconds);
    return value;
}

} // namespace

class NativeAdrenoTransport final : public Transport {
public:
    explicit NativeAdrenoTransport(std::unique_ptr<NativeApi> api) : api_(std::move(api)) {}
    ~NativeAdrenoTransport() override
    {
        for (auto& item : buffers_) {
            if (item.second.surfaceOwner) CFRelease(reinterpret_cast<CFTypeRef>(item.second.surfaceOwner));
        }
        buffers_.clear();
    }

    int initialize(std::string* why)
    {
        NativeAdrenoAbiParams params{};
        int error = api_->call(NativeAdrenoMethodQuery, nullptr, 0, &params, sizeof params);
        if (error) { setWhy(why, "NativeAdreno Query failed"); return error; }
        if (params.abi_version != NativeAdrenoAbiVersion) {
            setWhy(why, "NativeAdreno ABI mismatch", params.abi_version);
            return ENOTSUP;
        }
        if (!(params.flags & NativeAdrenoParamsHostImport) ||
            !(params.flags & NativeAdrenoParamsOwnedCoherent)) {
            setWhy(why, "NativeAdreno query lacks HostImport/OwnedCoherent");
            return ENOTSUP;
        }
        NativeAdrenoAbiDeviceInfo info{};
        error = api_->call(NativeAdrenoMethodGetDeviceInfo, nullptr, 0, &info, sizeof info);
        if (error) { setWhy(why, "NativeAdreno GetDeviceInfo failed"); return error; }
        if (info.chip_id != 0x06040001u) {
            setWhy(why, "not an Adreno 640", info.chip_id);
            return ENOTSUP;
        }
        const a6xx::DeviceProfile* profile = a6xx::profileForChip(info.chip_id);
        if (!profile) { setWhy(why, "no HakiOS A640 device profile"); return ENOTSUP; }
        if (info.gmem_base != profile->gmemBase || info.gmem_bytes != profile->gmemBytes) {
            setWhy(why, "NativeAdreno GMEM geometry differs from the HakiOS A640 profile");
            return ENOTSUP;
        }
        if (!(info.flags & NativeAdrenoDeviceClientIova) || !info.va_start || !info.va_size ||
            (info.va_start & (kPageAlign - 1)) || (info.va_size & (kPageAlign - 1))) {
            setWhy(why, "NativeAdreno client GPU address window is not usable");
            return ENOTSUP;
        }
        params_ = params;
        info_ = info;
        free_.clear();
        free_.emplace(info_.va_start, info_.va_size);
        ready_ = true;
        std::fprintf(stderr, "hakios-metal: AGXAccelerator ABI %u chip=%08x gmem=%llx+%llx va=%llx+%llx%s\n",
                     unsigned(params_.abi_version), unsigned(info_.chip_id),
                     (unsigned long long)info_.gmem_base, (unsigned long long)info_.gmem_bytes,
                     (unsigned long long)info_.va_start, (unsigned long long)info_.va_size,
                     (params_.flags & NativeAdrenoParamsOwnedCoherent) ? " coherent" : "");
        return 0;
    }

    int call(uint32_t request, void* data, size_t size) override
    {
        if (!data) return EINVAL;
        std::unique_lock<std::mutex> lock(mutex_);
        if (!ready_) return ENODEV;
#define RECORD(Type) if (size != sizeof(Type)) return EINVAL; Type& r = *static_cast<Type*>(data)
        switch (request) {
        case kGetParam: {
            RECORD(MsmParam);
            if (r.pipe != kPipe3D) return EINVAL;
            switch (r.param) {
            case kParamChipId: r.value = info_.chip_id; return 0;
            case kParamGpuId: r.value = 640; return 0;
            case kParamGmemSize: r.value = info_.gmem_bytes; return 0;
            case kParamGmemBase: r.value = info_.gmem_base; return 0;
            case kParamHighestBankBit: r.value = info_.highest_bank_bit; return 0;
            case kParamUbwcSwizzle: r.value = info_.ubwc_swizzle; return 0;
            case kParamMacrotileMode: r.value = info_.macrotile_mode; return 0;
            case kParamPriorities: r.value = 1; return 0;
            case kParamPpPgtable: r.value = 0; return 0;
            case kParamMaxFreq: r.value = 585000000ull; return 0;
            case kParamRaytracing: r.value = 0; return 0;
            case kParamFaults:
            case kParamSuspends: {
                NativeAdrenoAbiStatus status{};
                const int error = api_->call(NativeAdrenoMethodGetStatus, nullptr, 0, &status, sizeof status);
                if (error) return error;
                r.value = r.param == kParamFaults ? status.faults : status.suspends;
                return 0;
            }
            case kParamTimestamp: {
                NativeAdrenoAbiTimestamp timestamp{};
                const int error = api_->call(NativeAdrenoMethodGetTimestamp, nullptr, 0, &timestamp, sizeof timestamp);
                if (error) return error;
                r.value = timestamp.ticks;
                return 0;
            }
            default: return ENOTSUP;
            }
        }
        case kGemNew: {
            RECORD(MsmGemNew);
            if (!r.size || (r.size & (kPageAlign - 1)) || r.size > params_.max_bo_bytes ||
                (r.flags & ~(kBoWriteCombined | kBoGpuReadOnly))) return EINVAL;
            const uint64_t reserved = roundUp(r.size, kIovaAlign);
            const uint64_t at = reserveIova(reserved);
            if (!at) return ENOMEM;
            NativeAdrenoAbiBoAlloc alloc{r.size, 12, 0};
            NativeAdrenoAbiBoAllocReply allocated{};
            int error = api_->call(NativeAdrenoMethodBoAlloc, &alloc, sizeof alloc, &allocated, sizeof allocated);
            if (error) { releaseIova(at, reserved); return error; }
            NativeAdrenoAbiBoMap map{allocated.handle, at, 3u, 0u, 2u, 0u};
            NativeAdrenoAbiBoMapReply mapped{};
            error = api_->call(NativeAdrenoMethodBoMap, &map, sizeof map, &mapped, sizeof mapped);
            if (error || mapped.iova != at) {
                NativeAdrenoAbiBoFree freeRequest{allocated.handle};
                api_->call(NativeAdrenoMethodBoFree, &freeRequest, sizeof freeRequest, nullptr, 0);
                releaseIova(at, reserved);
                return error ? error : EIO;
            }
            const uint32_t handle = nextBuffer();
            Buffer buffer;
            buffer.native = allocated.handle;
            buffer.bytes = r.size;
            buffer.reserved = reserved;
            buffer.iova = at;
            buffers_.emplace(handle, std::move(buffer));
            r.handle = handle;
            return 0;
        }
        case kGemInfo: {
            RECORD(MsmGemInfo);
            const auto found = buffers_.find(r.handle);
            if (found == buffers_.end()) return ENOENT;
            if (r.info != kInfoGetIova) return ENOTSUP;
            r.value = found->second.iova;
            return 0;
        }
        case kGemClose: {
            RECORD(DrmGemClose);
            const auto found = buffers_.find(r.handle);
            if (found == buffers_.end()) return ENOENT;
            Buffer& buffer = found->second;
            if (buffer.cpu && !buffer.imported) {
                if (buffer.token) {
                    const kern_return_t unmapped = IOConnectUnmapMemory64(api_->port(), buffer.token, mach_task_self(),
                                                                          mach_vm_address_t(uintptr_t(buffer.cpu)));
                    if (unmapped == KERN_SUCCESS) buffer.cpu = nullptr;
                }
            }
            if (buffer.token) {
                NativeAdrenoAbiBoCpuUnmap unmap{buffer.native, buffer.token, 0};
                if (api_->call(NativeAdrenoMethodBoCpuUnmap, &unmap, sizeof unmap, nullptr, 0) == 0) buffer.token = 0;
            }
            NativeAdrenoAbiBoFree freeRequest{buffer.native};
            const int error = api_->call(NativeAdrenoMethodBoFree, &freeRequest, sizeof freeRequest, nullptr, 0);
            if (error) return error;
            const uintptr_t surface = buffer.surfaceOwner;
            const uint64_t iova = buffer.iova, reserved = buffer.reserved;
            buffers_.erase(found);
            releaseIova(iova, reserved);
            if (surface) CFRelease(reinterpret_cast<CFTypeRef>(surface));
            return 0;
        }
        case kSubmitQueueNew: {
            RECORD(MsmSubmitQueue);
            if (r.flags) return ENOTSUP;
            NativeAdrenoAbiQueue request{0}, reply{};
            const int error = api_->call(NativeAdrenoMethodCreateQueue, &request, sizeof request, &reply, sizeof reply);
            if (error) return error;
            if (!reply.queue) return EIO;
            const uint32_t id = nextQueue++;
            queues_.emplace(id, reply.queue);
            r.id = id;
            return 0;
        }
        case kSubmitQueueClose: {
            RECORD(uint32_t);
            const auto found = queues_.find(r);
            if (found == queues_.end()) return ENOENT;
            NativeAdrenoAbiQueue request{found->second};
            const int error = api_->call(NativeAdrenoMethodCloseQueue, &request, sizeof request, nullptr, 0);
            if (!error) queues_.erase(found);
            return error;
        }
        case kGemSubmit: {
            RECORD(MsmGemSubmit);
            return submitLocked(r);
        }
        case kWaitFence: {
            RECORD(MsmWaitFence);
            if (r.flags) return EINVAL;
            if (r.queueid && queues_.find(r.queueid) == queues_.end()) return EINVAL;
            const auto found = fences_.find(r.fence);
            if (found == fences_.end()) return EINVAL;
            const uint64_t nativeFence = found->second;
            fences_.erase(found);
            if (r.timeout.seconds < 0 || r.timeout.nanoseconds < 0 || r.timeout.nanoseconds >= 1000000000) return EINVAL;
            const uint64_t ns = timeoutNs(r.timeout);
            lock.unlock();
            NativeAdrenoAbiWaitFence wait{nativeFence, ns};
            return api_->call(NativeAdrenoMethodWaitFence, &wait, sizeof wait, nullptr, 0);
        }
        case kGemCpuPrep: {
            RECORD(MsmGemCpuPrep);
            const auto found = buffers_.find(r.handle);
            if (found == buffers_.end()) return ENOENT;
            const uint64_t fence = found->second.lastFence;
            const uint64_t ns = timeoutNs(r.timeout);
            if (r.timeout.seconds < 0 || r.timeout.nanoseconds < 0 || r.timeout.nanoseconds >= 1000000000) return EINVAL;
            if (!fence) return 0;
            lock.unlock();
            NativeAdrenoAbiWaitFence wait{fence, ns};
            const int error = api_->call(NativeAdrenoMethodWaitFence, &wait, sizeof wait, nullptr, 0);
            if (!error) {
                lock.lock();
                const auto again = buffers_.find(r.handle);
                if (again != buffers_.end() && again->second.lastFence == fence) again->second.lastFence = 0;
            }
            return error;
        }
        case kGemCpuFini: {
            RECORD(MsmGemCpuFini);
            if (buffers_.find(r.handle) == buffers_.end()) return ENOENT;
            return 0;
        }
        case kHakiosSurface:
            return surfaceLocked(static_cast<HakiosSurface*>(data), size);
        default:
            return ENOTSUP;
        }
#undef RECORD
    }

    void* map(uint32_t handle, uint64_t size) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        const auto found = buffers_.find(handle);
        if (found == buffers_.end() || found->second.bytes != size) return nullptr;
        Buffer& buffer = found->second;
        if (buffer.cpu) return buffer.cpu;
        if (buffer.imported) return nullptr;
        NativeAdrenoAbiBoCpuMap request{buffer.native};
        NativeAdrenoAbiBoCpuMapReply reply{};
        int error = api_->call(NativeAdrenoMethodBoCpuMap, &request, sizeof request, &reply, sizeof reply);
        if (error || !reply.token || reply.bytes < size) return nullptr;
        uint32_t options = kIOMapAnywhere;
        options |= (params_.flags & NativeAdrenoParamsOwnedCoherent) ? kIOMapCopybackCache : kIOMapWriteCombineCache;
        mach_vm_address_t address = 0;
        mach_vm_size_t length = 0;
        kern_return_t result = IOConnectMapMemory64(api_->port(), reply.token, mach_task_self(), &address, &length, options);
        if (result != KERN_SUCCESS || !address || length < size) {
            if (result == KERN_SUCCESS && address) {
                IOConnectUnmapMemory64(api_->port(), reply.token, mach_task_self(), address);
            }
            NativeAdrenoAbiBoCpuUnmap unmap{buffer.native, reply.token, 0};
            api_->call(NativeAdrenoMethodBoCpuUnmap, &unmap, sizeof unmap, nullptr, 0);
            return nullptr;
        }
        buffer.token = reply.token;
        buffer.cpu = reinterpret_cast<void*>(uintptr_t(address));
        return buffer.cpu;
    }

    void unmap(uint32_t handle, void* address) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        const auto found = buffers_.find(handle);
        if (found == buffers_.end()) return;
        Buffer& buffer = found->second;
        if (buffer.imported || !buffer.cpu || buffer.cpu != address || !buffer.token) return;
        const kern_return_t result = IOConnectUnmapMemory64(api_->port(), buffer.token, mach_task_self(),
                                                            mach_vm_address_t(uintptr_t(address)));
        if (result != KERN_SUCCESS) return;
        buffer.cpu = nullptr;
        NativeAdrenoAbiBoCpuUnmap unmap{buffer.native, buffer.token, 0};
        if (api_->call(NativeAdrenoMethodBoCpuUnmap, &unmap, sizeof unmap, nullptr, 0) == 0) buffer.token = 0;
    }

    int64_t nowNs() override { return api_->nowNs(); }

private:
    struct Buffer {
        uint64_t native = 0;
        uint64_t bytes = 0;
        uint64_t reserved = 0;
        uint64_t iova = 0;
        uint64_t lastFence = 0;
        void* cpu = nullptr;
        uint32_t token = 0;
        bool imported = false;
        uintptr_t surfaceOwner = 0;
    };

    uint32_t nextBuffer()
    {
        uint32_t id = nextBuffer_++;
        if (!id) id = nextBuffer_++;
        return id;
    }

    uint64_t reserveIova(uint64_t bytes)
    {
        for (auto it = free_.begin(); it != free_.end(); ++it) {
            const uint64_t start = it->first;
            const uint64_t end = start + it->second;
            const uint64_t at = roundUp(start, kIovaAlign);
            if (at > end || end - at < bytes) continue;
            free_.erase(it);
            if (at > start) free_.emplace(start, at - start);
            if (end > at + bytes) free_.emplace(at + bytes, end - at - bytes);
            return at;
        }
        return 0;
    }

    void releaseIova(uint64_t at, uint64_t bytes)
    {
        auto next = free_.lower_bound(at);
        if (next != free_.begin()) {
            auto previous = std::prev(next);
            if (previous->first + previous->second == at) {
                at = previous->first;
                bytes += previous->second;
                free_.erase(previous);
            }
        }
        next = free_.lower_bound(at);
        if (next != free_.end() && at + bytes == next->first) {
            bytes += next->second;
            free_.erase(next);
        }
        free_.emplace(at, bytes);
    }

    int surfaceLocked(void* data, size_t size)
    {
        if (size != sizeof(HakiosSurface)) return EINVAL;
        HakiosSurface& request = *static_cast<HakiosSurface*>(data);
        IOSurfaceRef surface = IOSurfaceLookup(IOSurfaceID(request.surface));
        if (!surface) return ENOENT;
        void* pixels = IOSurfaceGetBaseAddress(surface);
        const uint64_t allocation = IOSurfaceGetAllocSize(surface);
        const uint64_t rowBytes = IOSurfaceGetBytesPerRow(surface);
        const uint64_t width = IOSurfaceGetWidth(surface);
        const uint64_t height = IOSurfaceGetHeight(surface);
        const uint64_t planes = IOSurfaceGetPlaneCount(surface);
        if (!pixels || !allocation || rowBytes > UINT32_MAX || width > UINT32_MAX || height > UINT32_MAX ||
            planes > UINT32_MAX) {
            CFRelease(surface);
            return ENOENT;
        }
        const uint64_t wanted = uint64_t(request.handle);
        const uintptr_t pixelsAddress = reinterpret_cast<uintptr_t>(pixels);
        const uint64_t base = pixelsAddress & ~(kPageAlign - 1);
        const uint64_t offset = pixelsAddress - base;
        if (allocation > UINT64_MAX - offset) { CFRelease(surface); return EOVERFLOW; }
        const uint64_t bytes = roundUp(allocation + offset, kPageAlign);
        if (!bytes || bytes > params_.max_bo_bytes) { CFRelease(surface); return ENOMEM; }

        request.size = bytes;
        request.offset = uint32_t(offset);
        request.rowBytes = uint32_t(rowBytes);
        request.width = uint32_t(width);
        request.height = uint32_t(height);
        request.pixelFormat = uint32_t(IOSurfaceGetPixelFormat(surface));
        request.planes = uint32_t(planes);

        if (wanted == kHakiosDescribe) {
            CFRelease(surface);
            return 0;
        }

        const uint64_t reserved = roundUp(bytes, kIovaAlign);
        const uint64_t at = reserveIova(reserved);
        if (!at) { CFRelease(surface); return ENOMEM; }
        NativeAdrenoAbiBoImport import{uint64_t(base), bytes};
        NativeAdrenoAbiBoAllocReply imported{};
        int error = api_->call(NativeAdrenoMethodBoImport, &import, sizeof import, &imported, sizeof imported);
        if (error) { releaseIova(at, reserved); CFRelease(surface); return error; }
        NativeAdrenoAbiBoMap map{imported.handle, at, 3u, 0u, 2u, 0u};
        NativeAdrenoAbiBoMapReply mapped{};
        error = api_->call(NativeAdrenoMethodBoMap, &map, sizeof map, &mapped, sizeof mapped);
        if (error || mapped.iova != at) {
            NativeAdrenoAbiBoFree freeRequest{imported.handle};
            api_->call(NativeAdrenoMethodBoFree, &freeRequest, sizeof freeRequest, nullptr, 0);
            releaseIova(at, reserved);
            CFRelease(surface);
            return error ? error : EIO;
        }
        const uint32_t handle = nextBuffer();
        Buffer buffer;
        buffer.native = imported.handle;
        buffer.bytes = bytes;
        buffer.reserved = reserved;
        buffer.iova = at;
        buffer.cpu = reinterpret_cast<void*>(uintptr_t(base));
        buffer.imported = true;
        buffer.surfaceOwner = reinterpret_cast<uintptr_t>(surface);
        buffers_.emplace(handle, std::move(buffer));
        request.handle = handle;
        return 0;
    }

    int submitLocked(MsmGemSubmit& request)
    {
        if (request.flags != kPipe3D || request.fence_fd != -1 ||
            request.nr_in_syncobjs || request.nr_out_syncobjs || request.in_syncobjs || request.out_syncobjs ||
            !request.nr_bos || !request.nr_cmds || request.nr_cmds > NativeAdrenoAbiMaxBuffers ||
            !request.bos || !request.cmds) return EINVAL;
        const auto queue = queues_.find(request.queueid);
        if (queue == queues_.end()) return EINVAL;
        const auto* bos = reinterpret_cast<const MsmSubmitBo*>(uintptr_t(request.bos));
        const auto* cmds = reinterpret_cast<const MsmSubmitCmd*>(uintptr_t(request.cmds));
        NativeAdrenoAbiSubmit submit{};
        submit.queue = queue->second;
        submit.buffer_count = request.nr_cmds;
        submit.reserved = 0;
        submit.wait_fence = 0;
        submit.wait_timeout_ns = 0;
        for (uint32_t i = 0; i < request.nr_cmds; ++i) {
            const MsmSubmitCmd& command = cmds[i];
            if (command.type != kSubmitCmdBuf || command.nr_relocs || !command.size ||
                (command.size & 3) || (command.submit_offset & 3) || command.submit_idx >= request.nr_bos) {
                return EINVAL;
            }
            const MsmSubmitBo& source = bos[command.submit_idx];
            if ((source.flags & ~(kSubmitBoRead | kSubmitBoWrite)) || !source.flags) return EINVAL;
            const auto found = buffers_.find(source.handle);
            if (found == buffers_.end() || !found->second.iova) return EINVAL;
            const Buffer& buffer = found->second;
            if (command.submit_offset > buffer.bytes ||
                command.size > buffer.bytes - command.submit_offset) return EINVAL;
            submit.buffers[i] = {buffer.native, buffer.iova + command.submit_offset, command.size};
        }
        for (uint32_t i = 0; i < request.nr_bos; ++i) {
            const MsmSubmitBo& source = bos[i];
            if ((source.flags & ~(kSubmitBoRead | kSubmitBoWrite)) || !source.flags ||
                buffers_.find(source.handle) == buffers_.end()) return EINVAL;
        }
        NativeAdrenoAbiSubmitReply reply{};
        const int error = api_->call(NativeAdrenoMethodSubmit, &submit, sizeof submit, &reply, sizeof reply);
        if (error) return error;
        uint32_t token = nextFence++;
        if (!token) token = nextFence++;
        while (fences_.find(token) != fences_.end()) {
            token = nextFence++;
            if (!token) continue;
        }
        fences_.emplace(token, reply.fence);
        for (uint32_t i = 0; i < request.nr_bos; ++i) {
            const auto found = buffers_.find(bos[i].handle);
            if (found != buffers_.end()) found->second.lastFence = reply.fence;
        }
        request.fence = token;
        return 0;
    }

    std::unique_ptr<NativeApi> api_;
    std::mutex mutex_;
    bool ready_ = false;
    NativeAdrenoAbiParams params_{};
    NativeAdrenoAbiDeviceInfo info_{};
    std::map<uint64_t, uint64_t> free_;
    std::unordered_map<uint32_t, Buffer> buffers_;
    std::unordered_map<uint32_t, uint64_t> queues_;
    std::unordered_map<uint32_t, uint64_t> fences_;
    uint32_t nextBuffer_ = 1;
    uint32_t nextQueue = 1;
    uint32_t nextFence = 1;
};

std::unique_ptr<Transport> openKernelGpu(std::string* why)
{
    auto api = std::make_unique<NativeApi>();
    if (!api->open(why)) {
        kernelLogFormat("HK FAIL open: %s", why ? why->c_str() : "unknown");
        return nullptr;
    }
    auto transport = std::make_unique<NativeAdrenoTransport>(std::move(api));
    if (transport->initialize(why)) {
        kernelLogFormat("HK FAIL init: %s", why ? why->c_str() : "unknown");
        return nullptr;
    }
    kernelLogText("HK OK abi=2 chip=6040001");
    return transport;
}

} // namespace hakios::metal
