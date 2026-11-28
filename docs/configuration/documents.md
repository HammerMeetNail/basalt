# Documents

A message can carry a document, as on the hosted APIs: a PDF, an Office file or a text file, in a user turn or in a tool result. The model reads it on
every model and every API. Claude Code's Read tool sends a PDF this way, so asking Claude Code to read a paper, a datasheet or a spec
works against Basalt.

| API | Part | Bytes |
|---|---|---|
| Anthropic Messages | `{"type": "document", "source": {...}, "title": "...", "context": "..."}` | `source` of type `base64` (PDF or text), `text`, `content` or `url` |
| Chat Completions | `{"type": "file", "file": {"filename": "...", "file_data": "data:application/pdf;base64,..."}}` | `file_data` |
| Responses | `{"type": "input_file", "filename": "...", "file_data": "data:application/pdf;base64,..."}` | `file_data` or `file_url` |

A `url` source or a `file_url` is an `http(s)` URL, a `file:` URL or a path, read under the same rules as an image named that way
([image sources](image-sources.md)): from this machine any of them, from elsewhere only hosts and directories the server allows. A
harness on the same machine can name the file instead of sending its bytes on every turn.

## Pages

Basalt adds `"pages"` beside a document's other fields (`file.pages` in Chat Completions): pages and ranges such as `"1-5,8"`. Only
those pages are read, under their own numbers, and the frame says which (`read="1-5,8"`). With a path, a harness can hand the model
pages 40-55 of a long manual without parsing it.

## What the model sees

- A PDF's text layer, page by page, inside `<document name="..." pages="N">` with a `[page K]` line before each page, so the model can
  name pages. A `context` (Anthropic) comes first, in `<context>`.
- A page with no text whose content is an image (a scan) is that image, read by the vision encoder like any image in a message
  (`[page K: scanned, as an image]`). A page with under 200 characters of text (a slide, a stamped scan) gives its text and then its
  largest image, when that has at least 512 x 512 pixels (`[page K, with its image]`). Images need `--vision`; a system prompt cannot
  hold one. A page with neither text nor image says `[page K: no text]`.
- A Word (`.docx`) file is its paragraphs and tables (cells split by ` | `), a PowerPoint (`.pptx`) file its slides' text in
  presentation order (`[slide K]`, `slides="N"`), an Excel (`.xlsx`) file each sheet's rows (`[sheet NAME]`, `sheets="N"`).
- A text document (`text/*`, JSON, YAML, XML) is its text. A `content` document (Anthropic) is its own text and image blocks.

The same bytes give the same text every time, and a parsed PDF is kept, so a conversation that resends its document on every turn keeps
its cached prefix and parses it once.

## Refusals

Each is a 400 that names the document: a password-protected or unreadable PDF, more than 600 pages read, a page past the end, `pages`
on a text document, more than 64 MiB, a media type
other than PDF or text, text that is not UTF-8, a URL or path the image rules refuse. The server keeps no files: a `file_id` or a
`file` source is refused with the field to send instead. Citations are not produced. The [parser sandbox](#the-parser-sandbox) adds
its own: a reader past a limit, and every PDF or Office file where the sandbox can't run.

## The parser sandbox

pypdf, Pillow, zipfile and expat parse bytes that a request sends, so they run in a child process that holds nothing worth taking
(`serve/util/sandbox.py`). The server process never imports pypdf or Pillow. A child reads one input: a PDF, an Office file, a JPEG
(for its orientation tag) or a picture in a format the engine doesn't decode itself. PNG, BMP and GIF go straight to the engine.
Before it imports a reader, the child confines itself for good:

- **Files:** Landlock leaves it read access to `/usr`, Python's own files and `serve/` alone. The API key, the conversations, the
  config, the model, the GPU and `/proc` are out of reach, and it can write nowhere.
- **Processes and signals:** no `exec` and no new process or thread (`RLIMIT_NPROC` 0), so a reader can't start `jbig2dec` or
  Ghostscript. No signal or trace reaches a process outside it.
- **Network:** no TCP. Landlock doesn't cover UDP or named UNIX sockets; a server with no network, such as a container with none,
  closes those too.
- **Descriptors:** it starts with only its three pipes, so the server's sockets and files stay behind.
- **Answers:** a length-prefixed JSON header and a byte tail, never pickle. The server rebuilds each value from fields it checks and
  refuses an answer that doesn't fit.

| Input | Address space | CPU | Wall clock | Answer |
|---|---|---|---|---|
| PDF | 3 GiB | 120 s | 150 s | 512 MiB |
| Office file | 2 GiB | 60 s | 75 s | 256 MiB |
| Picture | 3 GiB | 60 s | 75 s | 320 MiB |

A child past a limit is stopped, and its request gets a 400 that names the input. At most four children run at once, at nice 10.

The jail needs Linux 6.12 or newer (Landlock ABI 6), and Python 3.13 or newer on glibc 2.34 or newer; in a container, its seccomp
profile must allow the Landlock calls. A probe child tries each escape before the first such input, and the server logs
`sandbox: on`, or `sandbox: off` with the reason. While it is off (Windows, macOS, an older kernel or Python), these inputs are
refused with a 400 that says why, and the probe runs again a minute later. Text documents and PNG, BMP and GIF pictures still work.
`serve/tests/test_sandbox.py` tries the same escapes.

## Example

```sh
curl -s 127.0.0.1:8080/v1/messages -H 'content-type: application/json' -d @- <<EOF
{"model": "model.basalt", "max_tokens": 1024, "messages": [{"role": "user", "content": [
  {"type": "document", "title": "paper.pdf",
   "source": {"type": "base64", "media_type": "application/pdf", "data": "$(base64 -w0 paper.pdf)"}},
  {"type": "text", "text": "What does section 3 measure?"}]}]}
EOF
```
