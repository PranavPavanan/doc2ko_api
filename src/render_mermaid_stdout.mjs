// render_mermaid_stdout.mjs
// Renders a Mermaid diagram and writes the PNG BYTES to stdout.
// No PNG file is ever written to disk -> nothing for an EDR/AV minifilter to lock.
//
// Input : Mermaid definition text on STDIN
// Output: raw PNG bytes on STDOUT (binary)
// Errors: human-readable message on STDERR, non-zero exit code
//
// NOTE: `puppeteer` is typically installed NESTED under the mermaid-cli package
// (@mermaid-js/mermaid-cli/node_modules/puppeteer), not at the top of the global
// node_modules. So we resolve puppeteer from mermaid-cli's own directory, the
// same way `mmdc` does. ESM `import` ignores NODE_PATH, hence createRequire.
import process from 'node:process'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

function listDir(d) {
	try {
		return fs.readdirSync(d).join(', ')
	} catch (e) {
		return '(cannot read: ' + (e && e.code ? e.code : e) + ')'
	}
}

function pickEntry(pkg) {
	if (pkg.module) return pkg.module
	if (pkg.exports) {
		const e = pkg.exports
		if (typeof e === 'string') return e
		const dot = e['.'] || e
		let rel = (dot && (dot.import || dot.node || dot.default)) || e.import || e.default
		if (rel && typeof rel === 'object') rel = rel.default || rel.import
		if (rel) return rel
	}
	return pkg.main || 'index.js'
}

function resolveEntry(req, name) {
	try {
		return req.resolve(name)
	} catch (err) {
		const pj = req.resolve(name + '/package.json')
		const dir = path.dirname(pj)
		const pkg = JSON.parse(fs.readFileSync(pj, 'utf8'))
		return path.join(dir, pickEntry(pkg))
	}
}

async function importViaRequire(req, name) {
	return import(pathToFileURL(resolveEntry(req, name)).href)
}

async function readStdin() {
	const chunks = []
	for await (const chunk of process.stdin) chunks.push(chunk)
	return Buffer.concat(chunks).toString('utf8')
}

async function main() {
	const definition = (await readStdin()).trim()
	if (!definition) {
		console.error('[wrapper] empty mermaid definition on stdin')
		process.exit(2)
	}

	const nm = process.env.DOC2KO_NODE_MODULES
	if (!nm) {
		console.error('[wrapper] DOC2KO_NODE_MODULES not set')
		process.exit(5)
	}

	const mcliDir = path.join(nm, '@mermaid-js', 'mermaid-cli')
	if (!fs.existsSync(mcliDir)) {
		console.error('[wrapper] mermaid-cli not found at: ' + mcliDir)
		console.error('[wrapper] global node_modules: ' + listDir(nm))
		console.error('[wrapper] global @mermaid-js: ' + listDir(path.join(nm, '@mermaid-js')))
		process.exit(5)
	}

	// Resolve puppeteer the way mmdc does: from mermaid-cli's own location.
	const anchor = createRequire(
		pathToFileURL(path.join(mcliDir, '__doc2ko_anchor__.cjs')).href,
	)

	let puppeteer
	try {
		const pNs = await importViaRequire(anchor, 'puppeteer')
		puppeteer = pNs.default || pNs
	} catch (e) {
		console.error('[wrapper] could not load puppeteer from mermaid-cli vantage: ' + (e && e.message ? e.message : e))
		console.error('[wrapper] mermaid-cli dir            : ' + mcliDir)
		console.error('[wrapper] mermaid-cli/node_modules   : ' + listDir(path.join(mcliDir, 'node_modules')))
		console.error('[wrapper] global node_modules        : ' + listDir(nm))
		console.error('[wrapper] global @mermaid-js         : ' + listDir(path.join(nm, '@mermaid-js')))
		process.exit(6)
	}

	// Load mermaid-cli entry directly from its package.json (avoids exports quirks).
	let renderMermaid
	try {
		const pkg = JSON.parse(fs.readFileSync(path.join(mcliDir, 'package.json'), 'utf8'))
		const mNs = await import(pathToFileURL(path.join(mcliDir, pickEntry(pkg))).href)
		renderMermaid = mNs.renderMermaid || (mNs.default && mNs.default.renderMermaid)
		if (typeof renderMermaid !== 'function') {
			console.error('[wrapper] renderMermaid export not found. available: ' + Object.keys(mNs).join(', '))
			process.exit(4)
		}
	} catch (e) {
		console.error('[wrapper] could not load @mermaid-js/mermaid-cli: ' + (e && e.stack ? e.stack : e))
		process.exit(7)
	}

	const launchOpts = {
		headless: 'new',
		args: [
			'--no-sandbox',
			'--disable-setuid-sandbox',
			'--disable-dev-shm-usage',
			'--disable-gpu',
		],
	}
	if (process.env.PUPPETEER_EXECUTABLE_PATH) {
		launchOpts.executablePath = process.env.PUPPETEER_EXECUTABLE_PATH
	}

	const browser = await puppeteer.launch(launchOpts)
	try {
		const out = await renderMermaid(browser, definition, 'png', {
			backgroundColor: 'white',
		})
		const data = out && out.data ? out.data : out
		if (!data || !data.length) {
			console.error('[wrapper] renderMermaid returned no data')
			process.exit(3)
		}
		await new Promise((resolve, reject) =>
			process.stdout.write(Buffer.from(data), (err) =>
				err ? reject(err) : resolve(),
			),
		)
	} finally {
		await browser.close()
	}
}

main().catch((e) => {
	console.error('[wrapper] ' + (e && e.stack ? e.stack : String(e)))
	process.exit(1)
})
