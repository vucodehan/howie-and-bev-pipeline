# Howie and Bev pipeline

One command turns a finished episode folder into a DaVinci Resolve project whose audio matches the delivered master, then checks that it does.

![Eight seconds from the sample: Howie on the stoop on his phone, Bev on the sofa answering, and Howie in close-up.](docs/media/demo.gif)

*The sample: three shots from the opening of an episode of my AI comedy series. The characters, voices and picture are AI-generated.*

## Why it exists

A master mix is made outside the editor. A Resolve project rebuilt by hand from the same takes usually does not sound like it: levels drift, a line lands a few frames off, and nobody can tell until someone listens. This builder lays out the project for you and proves the result with a **null test**: subtract one mix from the other and measure what is left. The quieter the remainder, the closer the two are.

## What Resolve gets

![DaVinci Resolve Studio with the generated project open: three shots on the video track, and four audio tracks for dialogue, laughs, room tone and the raw reference takes.](docs/media/resolve-timeline.png)

*The project exactly as the script builds it. No clips are placed by hand.*

| Track | Holds |
|---|---|
| V1 | Every picture segment in the cut list, with a marker per shot |
| A1 | Dialogue, gain-matched to the master, one clip per line |
| A2 | Laugh track, gain-matched |
| A3 | Room tone, gain-matched |
| A4 | The raw take audio for each line, muted, for reference |
| A5 | Effects, when an episode has them |

Every clip and track sits at 0 dB with no effects, so what you see is what you hear.

## How it works

```mermaid
flowchart LR
  A[Takes, stems,<br>cut list, master] --> B[Check the master]
  B --> C[Gain-match the stems<br>and null-test them]
  C --> D[Build the Resolve project<br>through its scripting API]
  D --> E[Export the project file<br>and read it back]
  E --> F[Frame-match the picture]
  F --> G[Render in Resolve and<br>null against the master]
```

- **It stops on a bad master.** A master that does not match its own records stops the build.
- **It flags a doubtful take for a person.** If a line in the dialogue stem does not match its take, the build carries on, but the result is `needs review` with the shot named, not a pass. If no line matches, it stops. A line played through a filter, such as a phone voice, is not checked against its take.
- **It checks the saved file, not the screen.** The exported `.drp` project file is opened and read: track names, clip order, frame positions, muted tracks and stray effects.
- **It does not overwrite your work.** A project name that is taken gets a number.

## Results on the sample

Measured on Resolve Studio 21.1, Windows, Python 3.12:

| Check | Result |
|---|---|
| Gain-matched stems against the master | -39.4 dB residual, 0.00 LU loudness difference |
| Resolve's own render against the master | -39.1 dB residual, 0.00 LU loudness difference |
| Read-back of the exported project | 10 of 10 checks passed |

The 51-second, 17-line episode the sample comes from passes the same audio test at -38.5 dB.

## Quick start

You need Python 3.12 and ffmpeg (with ffprobe) on your PATH.

```powershell
git clone https://github.com/vucodehan/howie-and-bev-pipeline.git
cd howie-and-bev-pipeline
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

**Audio checks only (no Resolve needed):**

```powershell
python -m episode_builder stems sample/demo
```

**Build the Resolve project (Resolve Studio on Windows):** set Preferences, System, General, External scripting using to **Local**, then:

```powershell
python -m episode_builder full sample/demo
```

<details>
<summary>All commands, the episode folder layout, and settings</summary>

| Command | What it does | Needs Resolve |
|---|---|---|
| `stems FOLDER` | Check the master, gain-match and null-test the stems, cut one file per line | No |
| `full FOLDER` | `stems`, `build` and `render` in order | Yes |
| `build FOLDER` | Create the project, export it, read it back, frame-match | Yes |
| `render FOLDER` | Render Resolve's audio and null it against the master | Yes |
| `readback FOLDER` | Re-check the exported project file | No |
| `simulate FOLDER` | Sum a project file's enabled audio and null it against the master | No |
| `inspect FILE.drp` | Print a project file's timelines and tracks | No |

`stems` and `full` exit with status 0 for a pass, 4 for `needs review`, and another number if something failed. The details are in `outputs/reports/build-report.json`.

An episode folder holds:

```text
outputs/NAME.mp4                    the delivered master
outputs/NAME.check.json             its frame count and duration
outputs/resolve/NAME-dialogue.wav   stems: dialogue, laughs, bed, and optionally sfx
shots/timeline.json                 the cut list: picture segments and dialogue lines
shots/takes/SHOT/VERSION.mp4        the take each segment plays
```

If Resolve is installed somewhere else, set `RESOLVE_EXE`, `RESOLVE_SCRIPT_API` and `RESOLVE_SCRIPT_LIB`. `FFMPEG` and `FFPROBE` override the PATH. `--lut NAME` puts a LUT from Resolve's LUT folder on every picture clip.

</details>

## Where this sits in the series

The full pipeline runs from a script to a finished episode: writing, character and set stills, video takes with voices, the cut and the mix, then this builder. The earlier stages are run by AI agents that follow written runbooks and make judgment calls, using Grok image and video generation, so they are not part of this package. This is the last stage: the deterministic one that anyone can clone and run.

The full end-to-end TV Show / Movie Maker pipeline is private — reach out via LinkedIn or [hanvu.si](https://hanvu.si) for live demos or commercial inquiries.

## How it was built

Built by directing AI coding agents. I set the design and the acceptance bar; the agents wrote the code.

## Credits and limits

- Picture and voices in the sample are AI-generated. The laugh track comes from CC0 (public domain) recordings on Freesound.
- The build path is Windows and Resolve Studio only. The free edition of Resolve does not allow external scripting.
- No license file: all rights reserved.
