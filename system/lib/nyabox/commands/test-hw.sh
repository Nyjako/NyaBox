# help: check Intel Quick Sync and temperatures; pass a file to benchmark iGPU vs CPU on a real ~30s clip of it
main() {
    echo "== CPU"; grep -m1 'model name' /proc/cpuinfo
    echo "== GPU devices"
    if [[ -e /dev/dri/renderD128 ]]; then
        ls -l /dev/dri
    else
        echo "no /dev/dri - no Intel GPU (normal in a VM); CPU-only x265 encoding still works"
    fi
    if [[ -n ${1:-} ]]; then
        echo "== Benchmarking $(basename "$1") - iGPU vs CPU on a real clip, using your current quality/preset settings"
        compose exec -T worker python3 -m mediactl.bench "$1"
        return
    fi
    [[ -e /dev/dri/renderD128 ]] || return 1
    echo "== VAAPI profiles (look for HEVCMain10 with VAEntrypointEncSlice)"
    vainfo --display drm --device /dev/dri/renderD128 2>/dev/null | grep -E 'Driver version|HEVC|H264|VP9|AV1' || true
    echo "== 10 s synthetic 1080p HEVC 10-bit encode via Quick Sync (inside the worker container)"
    compose exec -T worker /usr/lib/jellyfin-ffmpeg/ffmpeg -hide_banner -nostats -loglevel error -benchmark \
        -init_hw_device vaapi=va:/dev/dri/renderD128 -init_hw_device qsv=qs@va -filter_hw_device qs \
        -f lavfi -i testsrc2=size=1920x1080:rate=30 -t 10 \
        -vf 'format=p010le,hwupload=extra_hw_frames=64,format=qsv' -c:v hevc_qsv -profile:v main10 -preset slow \
        -f null - && echo "OK: 300 frames encoded (rtime under ~5 s = more than 2x real time)"
    echo "== Temperatures"; sensors 2>/dev/null | grep -E 'Package|Core' || true
}
