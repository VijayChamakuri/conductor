# Rehearsal tape for the demo. Fake provider, no API key.
# Render locally: vhs docs/demo.tape
# Postgres and the conductor-sandbox:local image must already be up.

Output docs/demo.gif
Set Shell zsh
Set Width 1200
Set Height 700
Set FontSize 16
Set Padding 16
Set TypingSpeed 20ms

Type "uv run conductor run \"Create a file named hello.txt whose contents are exactly: hello from conductor\" --provider fake --model fake-model --sandbox docker --direct"
Enter
Sleep 8s

Type "uv run conductor run \"Create a file named hello.txt whose contents are exactly: hello from conductor\" --provider fake --model fake-model --sandbox docker --crash-after observation --direct"
Enter
Sleep 8s

Type "uv run conductor resume $(ls -td workspaces/* | head -1 | xargs basename) --direct"
Enter
Sleep 4s

Type "uv run conductor run \"Create a file named hello.txt whose contents are exactly: hello from conductor\" --provider fake --model fake-model --sandbox docker --max-steps 1 --direct"
Enter
Sleep 8s

Type "uv run conductor eval run --provider fake --model fake-model --sandbox docker --tasks write-hello --k 1 --concurrency 1 --results-dir results/demo"
Enter
Sleep 12s

Type "uv run conductor eval report results/demo/$(ls results/demo)"
Enter
Sleep 4s
