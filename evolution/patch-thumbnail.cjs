const fs = require('node:fs');
const path = process.argv[2] || '/evolution/node_modules/baileys/lib/Utils/messages-media.js';
let code = fs.readFileSync(path, 'utf8');
function replaceOnce(before, after) {
  if (code.split(before).length !== 2) throw new Error('Unexpected Baileys source: ' + before.slice(0, 100));
  code = code.replace(before, after);
}
replaceOnce("import { Readable, Transform } from 'stream';", "import { Readable, Transform } from 'stream';\nimport { finished } from 'node:stream/promises';");
replaceOnce('export const extractImageThumb = async (bufferOrFilePath, width = 32) => {', 'export const extractImageThumb = async (bufferOrFilePath, width = 32, quality = 50) => {');
replaceOnce('img.resize(width).jpeg({ quality: 50 })', 'img.resize(width).jpeg({ quality })');
replaceOnce(".getBuffer('image/jpeg', { quality: 50 });\n        return {\n            buffer,", ".getBuffer('image/jpeg', { quality });\n        return {\n            buffer,");
replaceOnce('const { buffer, original } = await extractImageThumb(file);', `const bounded = (value, fallback, min, max) => {
            const n = Number(value);
            return Number.isInteger(n) && n >= min && n <= max ? n : fallback;
        };
        const width = bounded(process.env.PROMO_THUMB_WIDTH, 32, 32, 640);
        const quality = bounded(process.env.PROMO_THUMB_QUALITY, 50, 40, 95);
        const { buffer, original } = await extractImageThumb(file, width, quality);`);
replaceOnce('        encFileWriteStream.end();\n        originalFileStream?.end?.();\n        stream.destroy();', `        const completed = [finished(encFileWriteStream)];
        if (originalFileStream) completed.push(finished(originalFileStream));
        encFileWriteStream.end();
        originalFileStream?.end?.();
        await Promise.all(completed);
        stream.destroy();`);
fs.writeFileSync(path, code);
console.log('PromoCuiaba thumbnail patch applied');
