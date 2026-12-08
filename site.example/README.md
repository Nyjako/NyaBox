# site/ - your own preconfiguration baked into the ISO

Copy this folder to `site/` (git-ignored, so passwords never end up in git) and edit it.
`./build.sh` copies `site/` to `/etc/nyabox/` on the ISO, so the live system boots with
your NAS mounted and your ports/firewall set - handy when you rebuild and re-test often.

    cp -r site.example site && nano site/nyabox.conf site/storage/*

Everything here can also be done on the running system (`nyabox storage add`, editing
`/etc/nyabox/nyabox.conf` + `nyabox apply`) and is carried over by `nyabox install`.
