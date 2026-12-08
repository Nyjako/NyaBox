# help: check Intel Quick Sync (vainfo + 10 s HEVC 10-bit test encode) and temperatures
main() {
    echo "== CPU"; grep -m1 'model name' /proc/cpuinfo
    echo "== GPU devices"; ls -l /dev/dri 2>/dev/null || { echo "no /dev/dri - no Intel GPU (normal in a VM)"; return 1; }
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
