"""Apply the Windows UMA expert-cache fix to engine/src/core/expert_cache.cpp.

Placed at: tools/apply_uma_fix.py (relative to repo root).
Run from repo root: py -3 tools/apply_uma_fix.py

Idempotent: refuses if already patched, fails loudly if the baseline is unexpected.
"""
from pathlib import Path
import sys

p = Path("engine/src/core/expert_cache.cpp")
s = p.read_text(encoding="utf-8")

if "GlobalMemoryStatusEx" in s and "#elif defined(_WIN32)" in s:
    print("ALREADY PATCHED - nothing to do")
    sys.exit(0)

# --- Mod A: unconditional windows.h after #include <cstring> ---
anchor_a = "#include <cstring>\n"
insert_a = ("#include <cstring>\n"
            "#if defined(_WIN32)\n"
            "#include <windows.h>   // UMA free-RAM fix: GlobalMemoryStatusEx below\n"
            "#endif\n")
if anchor_a not in s:
    sys.exit("FAIL: include anchor not found")
s = s.replace(anchor_a, insert_a, 1)

# --- Mod B: replace the whole device_free_bytes() function ---
start = s.find("size_t device_free_bytes() {")
if start < 0:
    sys.exit("FAIL: device_free_bytes() not found")
end_marker = "\nbool read_expert_profile("
end = s.find(end_marker, start)
if end < 0:
    sys.exit("FAIL: function end marker not found")

new_fn = r'''size_t device_free_bytes() {
    size_t free_b = 0, total_b = 0;
    if (const cudaError_t e = cudaMemGetInfo(&free_b, &total_b); e != cudaSuccess) {
        free_b = 0;
        (void) cudaGetLastError();
        static std::atomic<int> said{(int) cudaSuccess};
        if (said.exchange((int) e) != (int) e)
            std::fprintf(stderr, "strata: the free graphics memory could not be read (%s, error %d); the expert cache "
                                 "counts it as none free, so it may start with no GPU slots. If this repeats, restart "
                                 "the computer.\n", cudaGetErrorString(e), (int) e);
    }
#if !defined(STRATA_HIP_GFX906)
    static std::atomic<int> uma_cache[64];
    bool unified_memory = false;
    {
        int dev = 0, v = 0;
        if (cudaGetDevice(&dev) == cudaSuccess && dev >= 0 && dev < 64) {
            int c = uma_cache[dev].load(std::memory_order_acquire);
            if (c == 0) {
                c = cudaDeviceGetAttribute(&v, cudaDevAttrIntegrated, dev) == cudaSuccess && v ? 1 : 2;
                uma_cache[dev].store(c, std::memory_order_release);
            }
            unified_memory = c == 1;
        }
    }
    if (unified_memory) {
        static const long gib = [] {
            const char* h = std::getenv("STRATA_UMA_HEADROOM_GIB");
            if (h == nullptr) return 6L;
            char* end = nullptr;
            const long v = std::strtol(h, &end, 10);
            if (end != h && *end == '\0' && v >= 0 && v <= 1024) return v;
            std::fprintf(stderr, "strata: STRATA_UMA_HEADROOM_GIB=%s is not a whole number of GiB (0-1024): using 6\n", h);
            return 6L;
        }();
        const unsigned long long head = (unsigned long long) gib << 30;
#if defined(__linux__)
        if (FILE* m = std::fopen("/proc/meminfo", "r")) {
            char line[256];
            unsigned long long kb = 0;
            while (std::fgets(line, sizeof line, m))
                if (std::sscanf(line, "MemAvailable: %llu kB", &kb) == 1) break;
            std::fclose(m);
            const unsigned long long avail = kb << 10;
            if (avail > head && avail - head > free_b) free_b = (size_t) (avail - head);
        }
#elif defined(_WIN32)
        // Windows APU: hipMemGetInfo sees only the BIOS carve-out; count OS-available RAM.
        MEMORYSTATUSEX ms{};
        ms.dwLength = sizeof ms;
        if (GlobalMemoryStatusEx(&ms)) {
            const unsigned long long avail = ms.ullAvailPhys;
            if (avail > head && avail - head > free_b) free_b = (size_t) (avail - head);
        }
#endif
    }
#endif
#if defined(STRATA_EC_NVML_FREE)
    static const bool device_wide = [] {
        const char* v = std::getenv("STRATA_VRAM_FREE");
        return v != nullptr && std::strcmp(v, "device") == 0;
    }();
    if (device_wide) {
        size_t nvml_b = 0;
        const bool got = nvml_device_free(nvml_b);
        static std::atomic<bool> said{false};
        if (!said.exchange(true)) {
            if (got)
                std::fprintf(stderr, "strata generate: STRATA_VRAM_FREE=device: free VRAM is read for the whole card "
                                     "(NVML: %lld MiB now; CUDA's figure for this process alone: %lld MiB)\n",
                             (long long) (nvml_b >> 20), (long long) (free_b >> 20));
            else
                std::fprintf(stderr, "strata generate: STRATA_VRAM_FREE=device: NVML did not answer (nvml.dll); free "
                                     "VRAM stays CUDA's figure for this process\n");
        }
        if (got) free_b = std::min(free_b, nvml_b);
    }
#endif
    return free_b;
}
'''
s = s[:start] + new_fn + s[end:]
p.write_text(s, encoding="utf-8", newline="\n")
print("PATCHED:", p)
print("braces:", new_fn.count("{"), new_fn.count("}"))
