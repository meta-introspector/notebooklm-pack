.PHONY: build install clean

build:
	cd /home/mdupont/03-march/28/notebooklm-pack && nix build 'path:.'

install: build
	cp -f /home/mdupont/03-march/28/notebooklm-pack/result/bin/notebooklm-pack ~/bin/

clean:
	cd /home/mdupont/03-march/28/notebooklm-pack && rm -f result
