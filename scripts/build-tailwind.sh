#!/bin/bash
# Збірка static/css/tailwind.css (замість cdn.tailwindcss.com, №993). Запуск з кореня репо; потрібен node/npm.
set -e
cd "$(dirname "$0")/../tools/tailwind"
npx --yes tailwindcss@3.4.19 -c tailwind.config.js -i input.css -o ../../static/css/tailwind.css --minify
