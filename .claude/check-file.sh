#!/bin/sh
# Быстрый линт одного файла: проверка синтаксиса Python, остальные типы пропускаются.
case "$1" in *.py) exec python3 -m py_compile "$1" ;; esac
