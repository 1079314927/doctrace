// README 两张主图预览：渲染 mermaid 后截图，输出 readme-preview.png
import puppeteer from 'puppeteer-core';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const URL = 'file:///D:/Code/doctrace-spike/out/figs/readme-preview.html';
const OUT = 'D:/Code/doctrace-spike/out/figs/readme-preview.png';
const W = 1760;

const browser = await puppeteer.launch({
  executablePath: EDGE,
  headless: true,
  args: ['--no-sandbox', '--disable-gpu'],
  defaultViewport: { width: W, height: 1200, deviceScaleFactor: 1.6 },
});

try {
  const page = await browser.newPage();
  page.on('pageerror', (e) => console.log('[pageerror]', e.message));
  await page.goto(URL, { waitUntil: 'networkidle0', timeout: 90000 });
  // 等两张 mermaid 图都渲染成 svg
  await page.waitForFunction(
    () => document.querySelectorAll('.mermaid svg').length >= 2,
    { timeout: 60000 }
  );
  const h = await page.evaluate(() => document.querySelector('.wrap').getBoundingClientRect().height);
  console.log('内容高度', h);
  await page.setViewport({ width: W, height: Math.ceil(h) + 60, deviceScaleFactor: 1.6 });
  await new Promise(r => setTimeout(r, 800));
  await page.screenshot({ path: OUT });
  console.log('截图已写入', OUT);
} finally {
  await browser.close();
}
