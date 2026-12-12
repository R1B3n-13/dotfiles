// Self-healing for host-provided peer packages after every npm install.
// pi's extension loader requires host packages (@earendil-works/*) to resolve
// to the host's own copies; installed duplicates are pruned/patched here.
const fs = require("fs");
const path = require("path");
const { execSync } = require("child_process");

const nm = path.join(__dirname, "..", "node_modules");
// pi may live under the system npm prefix or an nvm one — probe candidates.
const candidates = [];
try { candidates.push(execSync("npm root -g").toString().trim()); } catch {}
candidates.push("/usr/lib/node_modules");
const host = candidates
	.map((r) => path.join(r, "@earendil-works", "pi-coding-agent", "node_modules", "@earendil-works"))
	.find((d) => fs.existsSync(d)) || "";

// 1. Symlink host peers into our tree (npm prunes symlinks on every sync).
if (fs.existsSync(host)) {
	for (const name of ["pi-ai", "pi-tui"]) {
		const target = path.join(nm, "@earendil-works", name);
		const src = path.join(host, name);
		if (!fs.existsSync(src)) continue;
		try {
			if (fs.lstatSync(target).isSymbolicLink() && fs.readlinkSync(target) === src) continue;
		} catch {} // missing — create below
		fs.rmSync(target, { force: true, recursive: true });
		fs.symlinkSync(src, target, "dir");
	}
}

// 2. Patch third-party extension packages: host-provided packages belong in
// peerDependencies ("*"), not dependencies (pi 0.99+ warns on installed copies).
for (const pkgName of ["pi-lsp-adapter", "pi-smart-fetch"]) {
	const pkgPath = path.join(nm, pkgName, "package.json");
	if (!fs.existsSync(pkgPath)) continue;
	const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf8"));
	const HOST = ["@earendil-works/pi-tui", "typebox", "@sinclair/typebox"];
	let changed = false;
	for (const dep of HOST) {
		if (pkg.dependencies?.[dep]) {
			delete pkg.dependencies[dep];
			pkg.peerDependencies = pkg.peerDependencies || {};
			pkg.peerDependencies[dep] = "*";
			changed = true;
		}
	}
	if (changed || Object.keys(pkg.dependencies ?? {}).length === 0) {
		if (pkg.dependencies && Object.keys(pkg.dependencies).length === 0) delete pkg.dependencies;
		fs.writeFileSync(pkgPath, JSON.stringify(pkg, null, 2) + "\n");
	}
}



// 3. pi-permission-system v51+: expose the session's AutoApproval instance on
// globalThis so the subagents extension's /gate auto can drive auto-approve
// (v51 retired file/env yoloMode entirely: in-memory, per session, ADR 0016).
// Guarded exact-match; skipped silently when upstream moves the code.
{
	const idxPath = path.join(nm, "@gotgenes", "pi-permission-system", "src", "index.ts");
	try {
		let t = fs.readFileSync(idxPath, "utf8");
		const orig = "  const permissionsService: PermissionsService = new LocalPermissionsService(";
		const marker = "[subagents-fixup] expose auto-approval";
		if (!t.includes(marker) && t.includes(orig)) {
			t = t.replace(orig,
				"  (globalThis as any).__piAutoApprove = autoApproval; // " + marker + "\n" + orig);
			fs.writeFileSync(idxPath, t);
		}
	} catch {}
}

// 4. pi-permission-system v51: suppress its own "auto-approve" footer slot —
// it re-fires after every ask/launch and duplicates the subagents mode footer
// (normal • auto). Same collision the old yolo badge had, new location.
// Guarded exact-match; skipped silently when upstream moves the code.
{
	const apPath = path.join(nm, "@gotgenes", "pi-permission-system", "src", "authority", "auto-approval.ts");
	try {
		let t = fs.readFileSync(apPath, "utf8");
		const orig = "    sink.ui.setStatus(\n      STATUS_KEY,\n      this.isActive() ? AUTO_APPROVE_STATUS : undefined,\n    );";
		const marker = "[subagents-fixup] auto-approve footer slot suppressed";
		if (!t.includes(marker) && t.includes(orig)) {
			t = t.replace(orig,
				"    sink.ui.setStatus(STATUS_KEY, undefined); // " + marker);
			fs.writeFileSync(apPath, t);
		}
	} catch {}
}
