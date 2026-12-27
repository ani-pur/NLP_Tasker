#!/bin/sh
# Rebuilds logic/static/tailwind/*.css. Run it after using a new Tailwind class in a template listed in one of the
# configs here, and commit the result. Needs Node; the server and the Docker build don't.
# No --minify: it changes some colors slightly.
cd "$(dirname "$0")" || exit 1
for name in classic editorial; do
  npx -y tailwindcss@3.4.17 -c "$name.config.js" -i input.css -o "../logic/static/tailwind/$name.css" || exit 1
done
