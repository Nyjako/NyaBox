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
# RELEASE_WITH_REGKEYS enabled"). An earlier version of this line also apt-installed Debian's own
# intel-opencl-icd on top, which risked a second, independently-versioned IGC/LLVM toolchain
# alongside Jellyfin's - that's fixed by just not doing that; the Intel runtime is already there.
#
# That alone didn't fix it, though: Debian's own `hashcat` package (6.2.6, itself years behind
# upstream) segfaults in -I - the simplest possible invocation - with no OpenCL device or ICD
# involved at all (confirmed on real hardware: still crashes with OCL_ICD_FILENAMES pointed at a
# path that doesn't exist, so there's nothing for it to even probe). That's a bug in Debian's
# build, not the GPU runtime - installing upstream's own release instead sidesteps it entirely
# (and brings ~160 unrelated bug fixes along with it over such an old packaged version).
ARG HASHCAT_VERSION=8.1.0
# bzip2/xz-utils/zstd: decompressors for a downloaded wordlist hashcat.py feeds it through a pipe
# without ever writing out an uncompressed copy (gzip's already part of every Debian image).
# p7zip-full/curl: only needed to fetch+extract the hashcat release below, kept installed
# afterward too - both are small and harmless to have around in a box that already runs attached
# to the internet for RSS/torrents.
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv util-linux procps smbclient \
    bzip2 xz-utils zstd p7zip-full curl \
 && curl -fsSL -o /tmp/hashcat.7z \
    "https://github.com/hashcat/hashcat/releases/download/v${HASHCAT_VERSION}/hashcat-${HASHCAT_VERSION}.7z" \
 && 7zr x -o/opt /tmp/hashcat.7z \
 && ln -s "/opt/hashcat-${HASHCAT_VERSION}/hashcat.bin" /usr/local/bin/hashcat \
 && rm -f /tmp/hashcat.7z \
 && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/venv

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY mediactl /app/mediactl
WORKDIR /app
ENTRYPOINT []
CMD ["uvicorn", "mediactl.web:app", "--host", "0.0.0.0", "--port", "8000"]
