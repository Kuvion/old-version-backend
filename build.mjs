import { execSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync, readdirSync, rmSync, copyFileSync, mkdirSync } from 'node:fs';

const hash = (p) => createHash('sha256').update(readFileSync(p)).digest('hex').slice(0, 10);

mkdirSync('build', { recursive: true });
execSync('npx tailwindcss -c tailwind.config.js -i src/input.css -o build/tailwind.css --minify', { stdio: 'inherit' });

const hTw = hash('build/tailwind.css');
const hApp = hash('src/app.css');
const hJs = hash('src/app.js');

mkdirSync('static/css', { recursive: true });
mkdirSync('static/js', { recursive: true });
for (const f of readdirSync('static/css')) if (/^(tailwind|app)\.[0-9a-f]{10}\./.test(f)) rmSync('static/css/' + f);
for (const f of readdirSync('static/js')) if (/^app\.[0-9a-f]{10}\./.test(f)) rmSync('static/js/' + f);

copyFileSync('build/tailwind.css', `static/css/tailwind.${hTw}.css`);
copyFileSync('src/app.css', `static/css/app.${hApp}.css`);
copyFileSync('src/app.js', `static/js/app.${hJs}.js`);

const tpl = readFileSync('index.template.html', 'utf8');
writeFileSync('index.html', tpl
    .replace(/__TW__/g, hTw)
    .replace(/__APP__/g, hApp)
    .replace(/__JS__/g, hJs));
console.log('OK  index.html собран  (tw ' + hTw + ' · css ' + hApp + ' · js ' + hJs + ')');