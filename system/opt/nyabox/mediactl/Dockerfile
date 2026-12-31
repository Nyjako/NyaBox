# Built on top of the Jellyfin image so the encoder gets the exact same jellyfin-ffmpeg
# (Quick Sync/VAAPI enabled) and the layers are shared with the Jellyfin container.
ARG JELLYFIN_TAG=10.11.11
FROM jellyfin/jellyfin:${JELLYFIN_TAG}

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    FFMPEG=/usr/lib/jellyfin-ffmpeg/ffmpeg \
    FFPROBE=/usr/lib/jellyfin-ffmpeg/ffprobe \
    MEDIACTL_DATA=/srv/nyabox/mediactl

# hashcat's OpenCL backend reuses the same Intel GPU runtime this base image already carries for
# VAAPI tone-mapping (jellyfin-metapackages' Dockerfile.amd64 dpkg -i's intel-opencl-icd straight
# from Intel's GitHub releases, deliberately bypassing Debian's apt package - their own comment:
# "Do not use the intel-opencl-icd package from repo since they will not build with
# RELEASE_WITH_REGKEYS enabled"). Installing apt's intel-opencl-icd on top (as this line used to)
# segfaulted hashcat -I on real hardware: when apt's candidate outranks the version Jellyfin
# pinned, `apt-get install` silently upgrades it, pulling in a second, independently-versioned
# IGC/LLVM toolchain (libigc1, libllvmspirvlib11, libopencl-clang11, ...) alongside the one
# Jellyfin's own NEO build already depends on - two incompatible compiler stacks sharing the
# same OpenCL runtime is a known crash. Just add hashcat; the Intel runtime is already there.
# bzip2/xz-utils/zstd: decompressors for a downloaded wordlist hashcat.py feeds it through a pipe
# without ever writing out an uncompressed copy (gzip's already part of every Debian image).
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv util-linux procps smbclient \
    hashcat bzip2 xz-utils zstd \
 && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/venv

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY mediactl /app/mediactl
WORKDIR /app
ENTRYPOINT []
CMD ["uvicorn", "mediactl.web:app", "--host", "0.0.0.0", "--port", "8000"]
