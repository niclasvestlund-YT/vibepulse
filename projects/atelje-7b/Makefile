# Ateljé, one command per step. Run from projects/atelje-7b. See README.md.
PY ?= .venv/bin/python
PORT ?=

.PHONY: venv demo test art pack firmware flash

venv:
	python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt

demo:
	$(PY) host/render_demo.py demo-pages

test:
	cd host && ATELJE_TZ=Europe/Stockholm ../$(PY) -m unittest discover -s . -p 'test_*.py'

art:
	$(PY) host/make_open_art.py

pack:
	$(PY) host/pack_usage.py

# Needs an active ESP-IDF v5.5.5 shell (. ~/esp/esp-idf-v5.5.5/export.sh).
firmware:
	$(PY) firmware/build.py

flash:
	@test -n "$(PORT)" || (echo "usage: make flash PORT=/dev/ttyACM0" && false)
	$(PY) firmware/build.py --skip-art --flash $(PORT)
