// 截结果页（带答案卡）：先量 .wrap 高度再设视口，避免 Edge headless 夹取高度
import puppeteer from 'puppeteer-core';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const URL = 'file:///D:/Code/doctrace-spike/results/chain-docA.html';
const OUT = 'D:/Code/doctrace-spike/results/chain-docA.png';
const W = 1760;

const browser = await puppeteer.launch({
  executablePath: EDGE,
  headless: true,
  args: ['--no-sandbox', '--disable-gpu'],
  defaultViewport: { width: W, height: 1200, deviceScaleFactor: 1.4 },
});

try {
  const page = await browser.newPage();
  page.on('pageerror', (e) => console.log('[pageerror]', e.message));
  await page.goto(URL, { waitUntil: 'networkidle0', timeout: 60000 });
  const h = await page.evaluate(() => document.querySelector('.wrap').getBoundingClientRect().height);
  console.log('内容高度', Math.ceil(h));
  await page.setViewport({ width: W, height: Math.ceil(h) + 40, deviceScaleFactor: 1.4 });
  await new Promise((r) => setTimeout(r, 600));
  await page.screenshot({ path: OUT });
  console.log('截图已写入', OUT);
} finally {
  await browser.close();
}
