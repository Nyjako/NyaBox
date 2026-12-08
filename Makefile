# Common tasks. Run `make help`.
SHELL := /bin/bash
.PHONY: help iso dev-iso vm vm-disk vm-ssh vm-reset sync test lint dashboard venv
VENV := .venv

help:            ## this list
	@cat system/share/nyabox/banner.txt; echo
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-10s %s\n", $$1, $$2}'

iso:             ## build the ISO (Docker) -> out/
	./build.sh

dev-iso:         ## build the ISO with your SSH key for root (needed for `make sync` / `make vm-ssh`)
	./build.sh --dev-key

vm:              ## boot the newest ISO in QEMU (live mode, empty 40 GB virtual disk attached)
	scripts/vm.sh live

vm-disk:         ## boot the VM's disk (after `nyabox install` inside the VM)
	scripts/vm.sh disk

vm-ssh:          ## ssh into the live VM as root
	scripts/vm.sh ssh

vm-reset:        ## throw away the VM disk and start fresh
	scripts/vm.sh reset

sync:            ## push this working copy into the running live VM and apply it (no rebuild)
	scripts/vm-sync.sh

venv: $(VENV)/bin/activate   ## create .venv and install the dashboard's Python deps + pytest into it

$(VENV)/bin/activate: system/opt/nyabox/mediactl/requirements.txt
	python3 -m venv $(VENV)
	$(VENV)/bin/pip install -q --upgrade pip
	$(VENV)/bin/pip install -q -r system/opt/nyabox/mediactl/requirements.txt pytest python-multipart
	@touch $(VENV)/bin/activate

test: $(VENV)/bin/activate   ## python tests (needs ffmpeg) + shellcheck
	$(VENV)/bin/python -m pytest -q tests
	$(MAKE) lint

lint:            ## shellcheck all shell scripts
	shellcheck -x build.sh deploy.sh scripts/*.sh system/bin/* system/lib/nyabox/*.sh \
	    system/lib/nyabox/commands/*.sh system/lib/nyabox/usb-automount tests/*.sh system/etc/profile.d/*.sh

dashboard: $(VENV)/bin/activate   ## run the dashboard locally against fake qBittorrent/Jellyfin (http://localhost:8000, password: dev)
	@trap 'kill 0' EXIT; \
	$(CURDIR)/$(VENV)/bin/uvicorn tests.mock_services:qbit --port 18080 & $(CURDIR)/$(VENV)/bin/uvicorn tests.mock_services:jf --port 18096 & \
	cd system/opt/nyabox/mediactl && MEDIACTL_DATA=/tmp/mediactl-dev ADMIN_PASSWORD=dev QBIT_PASSWORD=qbitpw \
	  QBIT_URL=http://127.0.0.1:18080 JELLYFIN_URL=http://127.0.0.1:18096 $(CURDIR)/$(VENV)/bin/uvicorn mediactl.web:app --reload --port 8000
