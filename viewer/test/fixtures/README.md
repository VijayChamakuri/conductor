Both logs were captured from local, uncached fake-provider runs of `Create hello.txt`.
Workspace paths and the system prompt were removed from the recordings.
For `fallback.json`, the fake primary answers the first turn, then raises a retryable
error on both attempts at the second turn. A second fake provider answers on the
third attempt. Both runs use the same file tool and produce the same final answer.
