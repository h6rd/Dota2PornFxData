# Dota2PornFxData

Submission queue for the **[Dota2PornFx](https://github.com/h6rd/Dota2PornFxWeb)** mod catalog. Mods and updates sent through the [upload page](https://h6rd.github.io/Dota2PornFxWeb/upload.html) arrive here as pull requests and wait for review before they are published to the catalog.

> [!IMPORTANT]
> **Do not open pull requests here by hand.** Submissions are created automatically by the upload page. To add or update a mod, use the [upload page](https://h6rd.github.io/Dota2PornFxWeb/upload.html).

## How a submission moves

1. **Upload.** The upload page checks the archive and sends it to the uploader service, together with the mod's details and the version/time of the terms accepted in the upload dialog.
2. **Pull request.** The service creates a branch `submission/<id>` with a `pending/<id>/` folder (mod file, preview, `meta.json`) and opens a pull request. Its description lists the mod's name, category, tags, links and a **Terms** line recording that the upload terms were accepted.
3. **Automatic reports.** Bots comment on the pull request with a file inspection report and a preview of what would change in the catalog.
4. **Review.** A maintainer approves (merges) or rejects (closes) the pull request. The reason for a rejection is shown to the submitter in the upload page's history. Submissions that wait longer than 72 hours are closed automatically and can be resubmitted.
5. **Publishing.** The publish workflow runs daily (and on demand), moves approved mods from `pending/` into the main catalog repository, and removes them from `pending/`.
6. **Automatic fixes.** Before publishing, an autofix step rebuilds `backgrounds` submissions and repairs broken VPK files, see below.

## Automatic fixes

The autofix step lives in `scripts/autofix/`. It runs in its own job without access to any secrets (`autofix` in `publish.yml`), because it parses files from outside. The publish job only receives the finished archives, and `publish.js` refuses to publish a background that the step has not processed.

Each pull request also gets a note in the VPK Inspector comment that shows what will be changed. A submission that cannot be fixed stays in `pending/` and the publish run reports a failure.

### Backgrounds

Backgrounds come from many tools and sites, and their own panorama scripts break after game updates. So every approved `backgrounds` submission is rebuilt before it is published:

- the single `.webm` inside the `.vpk` is moved to `dota2pornfx/d2pfx_bg.webm`;
- everything else in the `.vpk` is dropped, including the author's own panorama files;
- the project's panorama files from `scripts/autofix/bg-template/vpk/` are added at the root of the `.vpk`;
- the `.vpk` and the `.zip` keep their original names, other files in the zip (readme and so on) are kept.

A submission whose `.vpk` is already exactly in this form is left untouched. A background that cannot be converted (no `.webm`, more than one `.webm`, a file that is not a WebM video, a broken or oversized archive) is not published.

**Updating the panorama files.** Put the compiled files (`.vxml_c`, `.vcss_c`, `.vjs_c`, ...) into `scripts/autofix/bg-template/vpk/`, keeping the `panorama/...` folder structure. Dotfiles in that folder are ignored. After a game update, replace the files there and commit.

### VPK hash repair

Some tools write a VPK v2 file whose self-hash section is missing (the header says 0 bytes, readers such as the Python `vpk` module used by Dota2-Minify require 48) or whose tree is truncated. Such a file fails to load with `Self hashes section size mismatch`.

Every pending submission of any category is checked, and the PR comment shows the result:

- a broken VPK up to 90 MB is repacked automatically (hash sections are added, a truncated tree is rebuilt, zeroed `_c` resource headers are restored from the CRC). The repaired file is opened with the `vpk` reader before it is accepted;
- a broken VPK larger than 90 MB, or one with non-standard hash sections, is not published. The PR comment and the publish failure say which file is broken. The author can repair it locally: `python scripts/autofix/vpk_fix.py file.zip` (a `.bak2` backup is written);
- VPK files that are fine are never touched. Zips without a VPK are ignored.

The size limit is `VPK_REPAIR_MAX_MB` (default `90`).

## Terms of submission

Mods sent through the upload page are published under the [Dota2PornFx Content License](https://github.com/h6rd/Dota2PornFxWeb/blob/main/LICENSE-CONTENT.md). Before the first submission the author accepts the terms shown in the upload dialog: that the mod is theirs (or they have the right to share it), that it may be hosted and distributed free of charge including to the approved projects, that it is licensed under the Content License, that h6rd may send takedown notices on their behalf against unauthorized copies, mirrors and paid resales, and that they keep all rights and may ask to change or remove it at any time. The full text is in section 5 of the license.

Valve assets inside a mod remain Valve's property.

## What is recorded

Each pull request records the mod's details, the submission date and the version/time of the accepted terms. For rate limiting and the submitter's own history, the service also stores a keyed hash of the network address (not the address itself). This is a record of what the submitter declared, not independent verification of authorship.

## Removal and corrections

Authors can ask for a mod to be removed, credited differently or published on other terms: Discord `.hrdq`, email `hrdq@proton.me` or an issue in the [main repository](https://github.com/h6rd/Dota2PornFxWeb/issues). Once authorship is confirmed, the mod is removed from the catalog within 7 days. Git history is not rewritten, so earlier versions may remain in history and forks.

## Contents

| Path | What it is |
|---|---|
| `pending/<id>/` | A submission waiting to be published (exists only on its branch until the pull request is merged) |
| `scripts/publish/` | `publish.js` publishes approved submissions to the catalog repository, `preview.js` builds the preview report for each pull request, `cleanup-branches.js` deletes published submission branches |
| `scripts/inspect/` | `vpk-inspector.py` builds the file inspection report for each pull request |
| `scripts/autofix/` | `autofix.py` rebuilds backgrounds and repairs broken VPK hashes (also `--check` mode for the PR note), `vpk_fix.py` does the same locally for authors, `bg-template/vpk/` holds the compiled panorama files for backgrounds, `requirements.txt` pins the Python dependency, `tests/` holds the tests |
| `scripts/maintenance/` | `clean-history.sh` strips old binary files from the git history |
| `.github/workflows/publish.yml` | Daily publish workflow |

Code in this repository is part of the Dota2PornFx project; see the [main repository](https://github.com/h6rd/Dota2PornFxWeb#license) for licensing.

This project is not affiliated with, endorsed by or sponsored by Valve Corporation. Dota 2 is a trademark of Valve Corporation.
