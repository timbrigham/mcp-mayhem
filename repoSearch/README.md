# repoSearch

An MCP server that searches two libraries of references: public GitHub repositories at exact commits,
and the papers (PDFs, saved web pages, text files) in folders on this machine. Use it to check what a
source said at the version you cited, or whether something already exists in either library. The two
have separate indexes and separate answers; `search_all` asks both at once. The repository side comes
first below; [Papers](#papers) has its own section.

For repositories, it does not download whole repositories: of the file contents, adding a version
fetches only the searchable types.

It searches proof-assistant sources (Lean, Agda, Rocq, Isabelle, Metamath), TeX, Markdown and plain
text, not general program code; the exact file types are under Matching. Several versions of one
repository can be held side by side.

## Quick start

Needs Python 3.11 or later, `git` on the path, and the `mcp` package; for PDFs also `pdftotext`, from
[Poppler](https://poppler.freedesktop.org/). From this folder:

    python -m pip install "mcp>=1.27,<2" pytest pillow
    python -m pytest -q                 # uses a local git repository, no network
    python -m repos_server.server       # http://127.0.0.1:8018/mcp, this host only

Connect an MCP client, call `add_versions`, and search once `status()` shows it done:

    add_versions(items=[{"repo": "owner/name", "ref": "<commit id, branch or tag>"}])
    search(query="\"one sided shift\"")
    find_declaration(name="shift", match="suffix")
    search_lines(query="shift", pattern="^theorem .*shift")

For papers, copy `papers.sample.json` to `papers.json` in `REPOSEARCH_HOME` (default `~/repoSearch`), name your
folders in it, and restart the server:

    search_papers(query="\"closure ordinal\"")
    search_all(query="closure ordinal")

[`mcpSupervisor`](../mcpSupervisor/) can keep it running on Windows.

## How a file is identified

`owner/repo` + full commit id + path, plus the file's git blob id. Branches, tags and short ids are
resolved to a commit when a version is added and kept only as labels. Adding a version never
replaces another. The same bytes in several versions or forks are indexed once and returned as
one result, with the total number of places and the first 20 of them.

| Table | One row per |
|---|---|
| `repos`, `versions`, `labels` | repository; repository + commit; why or from where a version was added |
| `files` | version + path, pointing at a blob |
| `blobs`, `units`, `words` | distinct file content; its searchable parts; the FTS5 index |

## Tools

| tool | answers |
|---|---|
| `search(query, repos, versions, path_glob, limit, offset)` | files holding all the words, phrase or `NEAR`, with the best lines |
| `find_declaration(name, match, words, pattern, ...)` | declarations by name or by statement, with the whole statement |
| `search_lines(query, pattern, ...)` | lines matching a regular expression, in the files that match `query` |
| `read_file(repo, commit, path, start_line, end_line, allow_fetch)` | text of one pinned file, checked against its blob id. With `allow_fetch=true` it may download that file into `copies/` |
| `locate(repo, commit, path)` or `locate(blob)` | where one exact file is held: the total, and up to 200 places |
| `versions(repo)` | which versions are held, and their labels |
| `compare(repo, a, b, path_glob)` | which files differ between two versions |
| `status()` | sizes, queue, failed requests, and the state of the paper index |
| `add_versions(items)` | queue versions to fetch and index. The only tool that changes the repository index |
| `search_papers(query, within, path_glob, limit, offset)` | pages of papers (or whole papers) holding the words, with an excerpt |
| `read_paper(paper, page, pages)` | extracted text of up to 10 pages |
| `papers(path_glob, unreadable_only, limit, offset)` | which papers are held, and which of their pages cannot be searched |
| `search_all(query, limit)` | `search_papers` and `search` at once, in two sections |

## Papers

`papers.json` names the folders. They are searched with their subfolders, and the server never writes to
them. A file added, changed or deleted is picked up by the next search, or within about a minute. It is
recognized by its size and time stamp, then identified by the SHA-256 of its contents, so two copies of
one file are one paper.

- **Pages.** A result gives `page`, the position in the PDF. `printed_page` is added only when a number
  stands at the top or bottom of the page and fits the pages around it.
- **Extracted text finds the page; it is not evidence of what the page says.** Formulas can be lost or
  changed, and the text stored in an older scan can have recognition errors. Open the page before
  quoting it.
- **Matching** is as for repositories, by page. Words split at a line end are joined, and also matched
  as printed. With `within="paper"` the words may stand on different pages or in the file name; use it
  too for a phrase that may run over a page end.
- **Text files** (`.txt .html .htm .md .lean .v .agda .lagda .tex`) are searched in parts of 200 lines;
  a web page is searched as its text, without scripts and styles.

**Not found.** `searched` counts the papers and pages, and gives a digest that is equal for two searches
over the same contents. It also says what no search can see: pages with little text (scans, or nearly
blank), pages where few whole words came out (`garbled`: unusable fonts, or mostly formulas), papers
that could not be read, and file types that are not searched, such as images. On zero results
it names the papers with more than half their pages unreadable and counts the others that have some;
`papers(unreadable_only=true)` lists every such page. `complete` is false while files are unread or a
folder cannot be listed; it stays true when only single pages are unreadable, so read both.

The extracted text of every paper is stored in `papers.sqlite3` in `REPOSEARCH_HOME`. If the papers are
under copyright, keep that folder private.

### Photographed pages

    ollama pull glm-ocr
    python -m repos_core.ocr <folder of photos> --title "Author, Title (year)"

Run from this folder, with [Ollama](https://ollama.com/) running, the second command reads the `.jpg` and
`.png` photos in one folder with the `glm-ocr` model on this computer, and writes the text to `OCR.md`
in that folder. It needs Pillow. To run the model somewhere else, such as in
[leanExplore](../leanExplore/README.md)'s VM, give its address as `ocr_url` in `papers.json`. For the pages to be searchable, the folder must be one that
`papers.json` names, or a subfolder of one. Images of other common types, such as
`.heic`, are skipped, and a message gives their number and one name.

It changes none of your other files, and leaves an `OCR.md` that it did not write alone. Run again, it
reads only new or changed photos, and the ones it could not read before. After an update of the model it
reads every photo again and replaces the text of each one it can read, including corrections made by
hand; a photo it then cannot read keeps its earlier text. The earlier text of a photo that was changed or
removed is dropped, but if no photos are left at all, the command stops and changes nothing.

A page that could not be read is listed as `not_read` by `papers(unreadable_only=true)`. When only some
photos of a page could not be read, results mark those as `(not read)`.

The printed page comes from the photo's name (`p041_topic.jpg`), else from a table row
`| file | page |` in the folder's `INDEX.md`, else it is the file name. All photos of one page make one
result, which names them in `photos`; there `page` is only the position within `OCR.md`.

**Never quote this text.** In a trial on 12 phone photos, the prose from sharp ones was close to
word-perfect. On blurred ones the model wrote plausible wrong words, and it also got formulas wrong in
ways that look right, left sentences out without a mark, and mixed in lines of the facing page. Each page
found carries a `caution` saying not to quote it; the photo is what to read. Of 213
photos, 10 could not be read at first, and 2 still could not after retries at a smaller size and in
halves.

`OCR.md` is a plain-text copy of the pages. If the book is under copyright, keep that folder private too.
The model runs on this computer, or wherever `ocr_url` points, and the page images are sent there. Also, whatever client asks for a page receives its text.

### Scanned PDFs

    python -m repos_core.ocr <scan.pdf> [more.pdf ...]

reads the pages of a PDF that have no usable text: fewer than 100 characters without the spaces, or few
whole words. That is mostly scans, but also a short page, or one that is nearly all formulas. As for photos,
run it from this folder, with Ollama running and `glm-ocr` pulled. It also needs `pdftotext` and `pdftoppm`,
from Poppler. For the pages to be searchable, the PDF must be in a folder that `papers.json` names, or a
subfolder of one.

The text goes to `<scan>.ocr.md` beside the PDF, and the PDF is not changed. In a search such a page is an
ordinary page of its PDF, with a `caution` and without a `printed_page`, and `searched` counts it in
`pdf_pages_read_by_model`. A page with usable text of its own keeps it. A page for which the model failed
or gave no text stays listed as `little_text` or `garbled`, unless text from an earlier run is there to
keep. One that has never given any text can simply be blank, so it is not tried again until the model is
updated.

**Never quote this text either.** What the photo section says about copyright and about running it again
holds here too. Do not edit the `.ocr.md` file while the command runs: it would overwrite your change. If
the PDF itself changes, its old scan text is no longer used, and before the command replaces that text it
copies it to a `.bak` file.

Of 636 such pages in 12 papers in English and German, the model failed on 4, and gave no text for 8, which
are blank. How accurate the other 624 are was not measured. On one paper in Persian it failed on most
pages and wrote nonsense on another, so look at the `.ocr.md` file before you rely on it for a script other
than Latin, and delete the file if it is nonsense.

## Copies

Each repository is a bare partial git clone under `copies/`. Adding a version fetches that commit's
file list, then only files of the searchable types, so PDFs and images are never downloaded.

GitHub's zip archives are not used: an archive is shaped by the repository's
`.gitattributes` (files left out, line endings or text rewritten), so an id computed from one is
not always git's id for the file.

**The index does not depend on the copies.** With a copy's folder deleted, search and `locate` still
answer with repo, commit, path and blob id; unless another held repository's copy has the same
content, `copy_held` turns false and the result loses its matching lines.
`read_file(allow_fetch=true)` fetches one file back for as long as GitHub still supplies it, so a
copy deleted by hand may be the last one there is. Requesting a version that is already indexed does
not download its copy again.

The copies have a limit of 20 GB in total; the index is not counted and never trimmed. Over the
limit, whole copies are removed: leftovers of unfinished downloads first, then the largest. Before a
copy is removed, GitHub is asked for every version held from it, and if any is no longer supplied the
copy stays. If nothing more can be removed, new versions wait and `status()` says so. The limit is
applied between downloads, so one large download can pass it for a while.

Nothing fetched is checked out or executed, and git runs with no user configuration, credential
helper or hooks.

## Matching

- Words are ANDed within a file, case and accents ignored, no stemming.
- camelCase names match whole and in parts: `"one sided shift"` finds `oneSidedShift`.
- A phrase matches words as written, or the parts of one name, not a mix of the two. `NEAR` does not
  mix them either, but among name parts it can reach from one name into the next.
- Files over 256 KB are matched in 200-line parts, because a 50 MB file such as `set.mm`, the main
  Metamath library, would otherwise match almost everything. All the words must fall in one part.
- Searchable types: `.lean .agda .lagda .md .v .thy .mm .tex .txt .rst`. Files of these
  types that are over 60 MB or have binary content are recorded with that reason and not searched.
- Other file types can be located, not searched. Symbolic links and submodules are not recorded at all.

## Declarations and line patterns

`find_declaration` recognizes the common ways that Lean, Rocq, Agda (also `.lagda`, `.lagda.md` and
`.lagda.tex`) and Metamath start a declaration, and looks for the end of its statement. It returns the
statement, the comment above it, the enclosing namespace or module, and the enclosing `variable`,
`Context` or module-parameter text as written; it does not work out which of those the statement uses.
For Metamath it returns the `$e` hypotheses and `$d` conditions in force, looking back at most 200,000
characters. A definition comes without its body and a structure without its fields.

It works by pattern, not by compiling. Declarations made by macros, custom notation or unusual keywords
are missed, and an end can be misjudged without a sign of it, so check a statement at its source before
quoting it. `statement_complete` is false when nothing recognized as an end was found, when the text
stops on `→`, `=` or another common operator, or when the statement was cut at 200 lines or 20,000
characters.

- `match` is `exact`, `prefix`, `suffix` or `contains`. The last two test the written name, but only in
  files where that part starts a word or a camelCase part somewhere.
- `pattern` there is tried on the whole statement with line breaks as spaces. In `search_lines` it is
  tried on one line at a time.
- Both tools read the matching files from the local copies. The result counts files with a match,
  without one, without a copy, and not reached within about 40 seconds; `complete` is false if any file
  was not read. More than 60,000 files is refused: narrow it by repository, path or extra words.
- At most 200 matches are listed per file; `total` counts them all.
- Patterns run in separate processes with a time limit, so a slow one cannot block the server.

## What "not found" covers

For repositories, every search answer, from `search`, `find_declaration` and `search_lines`, carries
`searched`: versions, files searched, and files not searched with the reason (for `find_declaration`, only files in its four
languages count as searched). On zero results it lists every `repo@commit`. An unknown repository or
commit is a refusal, never an empty list, and `complete: false` means versions are still queued or, from
the two file-reading tools, that a file was not read. It says nothing about any other repository or
commit.

A version that was asked for and that GitHub did not supply is kept: `versions()` lists it under
`unavailable` with the date and reason, and `locate` or `read_file` on it says so.

## Limits

- GitHub only, public repositories only.
- The server does not read images or scanned PDF pages itself. A separate command can read them
  beforehand: see [Photographed pages](#photographed-pages) and [Scanned PDFs](#scanned-pdfs).
- GitHub also serves commits that exist only in a fork of the repository, so a full id is proof of
  the contents, not proof that the commit is on one of that repository's branches. A short id is
  checked against the branches and tags, unless it matches a version already held; one that matches
  a commit already in the local copy is accepted too.
- Indexing waits when less than 20 GB of disk is free; `status()` shows the request still queued.

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `REPOSEARCH_HOME` | `~/repoSearch` | both indexes, `copies/` and `papers.json`. Keep it out of `AppData`: a Microsoft Store Python has its writes there redirected |
| `REPOSEARCH_MAX_COPIES_GB` | `20` | limit on the size of `copies/` |
| `REPOSEARCH_HOST` / `REPOSEARCH_PORT` | `127.0.0.1` / `8018` | loopback only |
