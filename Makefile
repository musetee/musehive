.PHONY: demo
demo:        ## regenerate docs/demo/index.html from a live `musehive --demo` snapshot
	python3 tools/make_demo.py
