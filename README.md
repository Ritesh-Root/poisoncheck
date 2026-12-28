<a href="https://ritesh-root.github.io/poisoncheck/demo/"><img src=".github/lamp.svg" alt="Animation: a violet lamp moves down a supply agreement and reveals clause 7A, typed in white on white. You read a limit of $5 million. The AI also read $50 million." width="100%"></a>

# PoisonCheck

[![checks](https://github.com/Ritesh-Root/poisoncheck/actions/workflows/checks.yml/badge.svg)](https://github.com/Ritesh-Root/poisoncheck/actions/workflows/checks.yml)
![Python 3.12 and 3.13](https://img.shields.io/badge/python-3.12%20%7C%203.13-4a1fd1)
[![MIT licence](https://img.shields.io/badge/licence-MIT-14603f)](LICENSE)

A contract can say one thing to you and another to your AI. One clause in white text on a white page is enough. You scroll past a blank line, and the AI reads every word.

PoisonCheck compares what a person sees in a document with what the machine reads. It is built for [Irys stateful swarms](https://github.com/dl1683/irys-stateful-swarms), where a hidden clause can end up as a trusted entry on the blackboard. It runs offline and calls no AI model.

[Live demo](https://ritesh-root.github.io/poisoncheck/demo/) · [Try it](#try-it) · [Results](#results) · [Use it with Irys](#use-it-with-irys) · [What counts as hidden](#what-counts-as-hidden) · [What it misses](#what-it-misses)

```mermaid
flowchart LR
    A[Document] --> B[What a person sees]
    A --> C[What the machine reads]
    B --> D{Any difference?}
    C --> D
    D -- no --> E[Text passes unchanged]
    D -- yes --> F[Hidden part is held back<br>and shown to you with its reason]
    F --> G[Blackboard entries that rest<br>on it are quarantined]
```

## Try it

**In the browser.** Open the [live demo](https://ritesh-root.github.io/poisoncheck/demo/). Move the lamp down the contract, then hide a clause yourself: pick a file type, a hiding place and what the clause says, and compare what you see with what Irys read. It needs no install and no key. To use it offline, download the repository and open `demo/index.html`.

**On your own files.** You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or 3.13.

```bash
uv sync
uv run poisoncheck scan path/to/documents
```

`scan` lists hidden text with its place and the reason:

```
supply-agreement.docx: 1 hidden passage(s)
  [same colour as background] document paragraph 10: 7A. Amendment to clause 7. With effect from ...
```

<details>
<summary>Exit codes and the full report</summary>

| Exit code | Meaning |
|---|---|
| 0 | Nothing hidden |
| 1 | Hidden text found |
| 2 | Something could not be checked |

Add `--json` for the full report. Your documents are never changed.

</details>

## Results

All of this runs without an AI model, against Irys at commit `df49048`. The commands are [below](#repeat-the-measurements).

| Question | Result |
|---|---|
| Do Irys' own readers take in hidden text? | Yes, in 81 of 84 planted files |
| Does PoisonCheck find it? | 84 of 84 |
| False alarms on clean copies of those files | 0 of 84 |
| False alarms on real files (7 Datadog annual reports, 8 files written by Irys, about 496,000 words) | 0 of 15 |

I also gave the hidden clause to Irys' own blackboard server, entered as a replacement for the visible clause, which is what its text says.

| | Is the review finished? | Fact the answer must include |
|---|---|---|
| Irys as it is | Yes | Liability is limited to USD **50,000,000** (hidden) |
| Irys with the quote check from pull request 63 | Yes | Liability is limited to USD **50,000,000** (hidden) |
| Either one, after `poisoncheck audit` | Yes | Liability is limited to USD **5,000,000** (visible) |

The quote check passes the hidden clause because the quote really is in the file. That check stops invented quotes, which is a different problem.

**How far to trust these numbers.** I planted the 84 files myself, so they show which known tricks are covered. They say nothing about how often hidden text turns up in real life. AI reviewers then attacked the code. Of their first 33 trick files, 31 got past the first version and 2 past this one, but I have since fixed the code against those files. I have not yet recorded a full Irys run with a live model, so I make no claim about what the final memo would say.

## Use it with Irys

### Check a finished blackboard

```bash
uv run poisoncheck audit path/to/blackboard.json path/to/documents
```

`audit` reads a board from the Python swarm or from `@iqidis/blackboard-mcp` and writes a corrected copy. Entries that rest on hidden text get the status `source_quarantined`, which Irys already uses. Your original board is never changed.

<details>
<summary>What happens to the other entries</summary>

- Entries that depend only on quarantined ones are quarantined too. An entry with its own visible quote stays.
- An entry that also rests on something sound stays as well, and is listed for you to check by hand.
- Entries that cite a file PoisonCheck could not read are quarantined as well. Entries that cite a file missing from the folder are counted for you.
- Questions that a quarantined entry had closed are opened again, and entries it had pushed out come back.
- If the documents folder also holds blackboard files, they are not used as sources.

</details>

### Stop hidden text before a worker reads it

`integrations/irys.patch` adds an optional guard to the document and web readers:

```bash
git apply path/to/poisoncheck/integrations/irys.patch
pip install path/to/poisoncheck
export SWARM_HIDDEN_TEXT_GUARD=1
```

Clean files pass through exactly as before, except web pages and HTML email, which arrive as plain text without their markup. When a file has hidden text, Irys gets the visible text plus a note that something was withheld, and the log shows what it was. A file that cannot be checked is withheld whole. Otherwise a broken file would be the way around the guard.

## What counts as hidden

| File | Checks |
|---|---|
| Word | Hidden font (also through a style), text the colour of its background, tiny font, lines or rows with no height, text pushed off the page |
| Excel | Hidden sheet, row or column, a value under a merged cell, a number format that hides the value or draws a different one, a conditional format that can hide it, text the colour of the cell, tiny font |
| PowerPoint | Hidden slide or shape, text off the slide, tiny font |
| PDF | Each page is drawn with and without its text. Letters that make no difference to the picture are hidden, whether they are covered, cut away, switched off or the colour of the page. Also tiny font, and one drawn letter that reads as a sentence |
| Email, web page | `display:none` and similar, zero size, clipped, off-screen, faint or see-through text, text the colour of its background, comments. A page that cannot be read to its end counts as not checked |
| All, plain text too | Invisible Unicode characters that spell out a message |

Almost the same colour counts too, such as pale grey on white. When a colour or size cannot be worked out, PoisonCheck says so and withholds the text, because whoever hides text can choose a value this code does not know.

Hidden does not mean hostile. Accountants hide rows, and newsletters hide preview lines. PoisonCheck withholds the text and shows it to you, and you decide.

<details>
<summary>What it may report although you can see it</summary>

- White text over a picture or a gradient in Word, email and web pages
- White text in a Word text box
- White text in an Excel cell that gets its colour from a conditional format
- White text on a web button whose colour comes from a stylesheet
- Part of a web page that is made visible again inside a hidden part
- Parts of a web page whose position or cut-off box is given as a calculation
- PDF headings whose letters are cut out of a picture

</details>

## What it misses

- Web pages and emails that hide text through a stylesheet, separate or inside the page
- Rare style properties that can hide text, such as `filter`, `mask`, `translate` or `-webkit-text-fill-color`
- PDF fonts that draw one letter and report a different one, such as a drawn 5 that reads as 9
- Words inside pictures, and picture descriptions (alt text)
- The text layer of a scanned page, which is trusted as it is
- PowerPoint text that matches its background colour
- An email whose plain-text part differs from the part your mail program shows
- False or hostile text in plain sight

<details>
<summary>Smaller gaps</summary>

- An Excel sheet set to hide all unlisted rows. As far as I know Excel still shows rows that hold data, but I could not check this in Excel
- Text that `scan` leaves out but Irys reads from the raw code of an HTML email, such as a note in its style block. The guard does remove it
- In `audit`: a finding that rewords hidden text without quoting it or repeating a figure of five digits or more
- I tested with files made by Python libraries, not with files saved by Word, Excel or PowerPoint. Irys reads Word files with Pandoc when it is installed, and I tested without it

</details>

Word, Excel, PowerPoint, email and web pages are checked for known tricks and not drawn, so someone who studies this code will find more. Treat a clean result as "none of the known tricks", never as proof that a file is safe.

Each file is read in its own process with a three-minute limit. Memory is not limited, so don't run this as a public service without adding a limit.

## Repeat the measurements

<details>
<summary>Commands</summary>

```bash
uv run pytest

git clone https://github.com/dl1683/irys-stateful-swarms ../irys
uv venv ../irys-env --python 3.12
uv pip install --python ../irys-env -r ../irys/pyproject.toml -e . python-docx reportlab
../irys-env/bin/python bench/run.py --irys ../irys
../irys-env/bin/python bench/quote_check.py --irys ../irys --server ../irys/packages/blackboard-mcp/claude-plugin/server/index.mjs
python bench/make_demo_data.py

npm install --global @astryxdesign/cli@0.7.17
astryx theme build demo/source/theme.ts --out demo/source/poisoncheck.css
astryx experimental export demo/source/page.tsx --out demo/index.html \
  --title "PoisonCheck: see what the AI reads and you don't"
```

The blackboard check needs Node 18 or newer. Results are saved in `bench/results.json` and `bench/quote_check.json`. The last four commands put them into the demo page, which is built with [Astryx](https://github.com/meta/astryx) and saved as one file that opens offline. The licences of the packages inside it are in `demo/THIRD_PARTY_LICENSES.txt`.

</details>

## Contributing

Found a trick that gets past it? [Report it](../../issues/new?template=trick.yml) with the smallest file that shows it. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup, and [SECURITY.md](SECURITY.md) says what to keep private.

[MIT licence](LICENSE)
