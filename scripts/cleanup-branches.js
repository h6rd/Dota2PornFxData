const { spawnSync } = require("node:child_process");

const DATA_DIR = process.env.DATA_DIR || ".";
const REPO = process.env.GITHUB_REPOSITORY;
const BASE_BRANCH = process.env.BASE_BRANCH || "main";
const PREFIX = "submission/";
const DRY_RUN = process.env.DRY_RUN === "true";

function exec(cmd, args) {
  const res = spawnSync(cmd, args, { encoding: "utf8", maxBuffer: 32 * 1024 * 1024 });
  if (res.error) throw res.error;
  if (res.status !== 0) throw new Error(`${cmd} ${args.join(" ")} failed: ${res.stderr.trim()}`);
  return res.stdout;
}

const git = (...args) => exec("git", ["-C", DATA_DIR, ...args]);
const lines = (out) => out.split("\n").filter(Boolean);

function listBranches() {
  return lines(git("ls-remote", "--heads", "origin", `refs/heads/${PREFIX}*`)).map((line) => {
    const [sha, ref] = line.split("\t");
    return { sha, name: ref.replace("refs/heads/", "") };
  });
}

function listPulls(branch) {
  const head = encodeURIComponent(`${REPO.split("/")[0]}:${branch}`);
  const out = exec("gh", [
    "api", `repos/${REPO}/pulls?state=all&head=${head}&per_page=100`, "--paginate",
    "--jq", ".[] | {number, state, merged_at, sha: .head.sha, base: .base.ref}",
  ]);
  return lines(out).map((line) => JSON.parse(line));
}

function submissionIds(prNumber) {
  const out = exec("gh", [
    "api", `repos/${REPO}/pulls/${prNumber}/files`, "--paginate",
    "--jq", '.[] | select(.status != "removed") | .filename',
  ]);
  return [...new Set(lines(out).map((f) => f.match(/^pending\/([^/]+)\//)?.[1]).filter(Boolean))];
}

function pendingOnBase() {
  git("fetch", "--depth=1", "origin", BASE_BRANCH);
  const out = git("ls-tree", "-d", "--name-only", "FETCH_HEAD", "--", "pending/");
  return new Set(lines(out).map((p) => p.replace(/^pending\//, "")));
}

function main() {
  if (!REPO) throw new Error("GITHUB_REPOSITORY is not set");

  const candidates = [];
  let failures = 0;

  for (const branch of listBranches()) {
    try {
      const pulls = listPulls(branch.name);
      if (!pulls.length) {
        console.log(`keep ${branch.name}: no pull request found for this branch`);
        continue;
      }
      if (pulls.some((p) => p.state === "open")) {
        console.log(`keep ${branch.name}: has an open pull request`);
        continue;
      }
      const merged = pulls.find((p) => p.merged_at && p.base === BASE_BRANCH && p.sha === branch.sha);
      if (!merged) {
        const info = pulls
          .map((p) => `#${p.number} merged=${Boolean(p.merged_at)} base=${p.base} head=${p.sha.slice(0, 7)}`)
          .join("; ");
        console.log(`keep ${branch.name}: no merged PR into ${BASE_BRANCH} matches branch tip ${branch.sha.slice(0, 7)} (${info})`);
        continue;
      }
      const ids = submissionIds(merged.number);
      if (!ids.length) {
        console.log(`keep ${branch.name}: merged PR #${merged.number} has no files under pending/`);
        continue;
      }
      candidates.push({ ...branch, ids });
    } catch (err) {
      failures++;
      console.warn(`keep ${branch.name}: ${err.message}`);
    }
  }

  console.log(`Branches ready to delete after the pending/ check: ${candidates.length}`);
  if (candidates.length) {
    const pending = pendingOnBase();
    for (const { name, sha, ids } of candidates) {
      const waiting = ids.filter((id) => pending.has(id));
      if (waiting.length) {
        console.log(`keep ${name}: still in pending/ on ${BASE_BRANCH}: ${waiting.join(", ")}`);
        continue;
      }
      if (DRY_RUN) {
        console.log(`would delete ${name} (${sha})`);
        continue;
      }
      try {
        git("push", `--force-with-lease=refs/heads/${name}:${sha}`, "origin", `:refs/heads/${name}`);
        console.log(`deleted ${name} (${sha})`);
      } catch (err) {
        failures++;
        console.warn(`keep ${name}: ${err.message}`);
      }
    }
  }

  if (failures) process.exitCode = 1;
}

main();