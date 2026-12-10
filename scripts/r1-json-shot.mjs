// 把「middle.json vs content_list.json」的结构示意图截成 PNG
import puppeteer from 'puppeteer-core';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const URL = 'file:///D:/Code/doctrace-spike/out/json-diff.html';
const OUT = 'out/json-diff.png';

const browser = await puppeteer.launch({
  executablePath: EDGE,
  headless: true,
  args: ['--no-sandbox', '--disable-gpu'],
  defaultViewport: { width: 1780, height: 1000, deviceScaleFactor: 1.6 },
});

try {
  const page = await browser.newPage();
  await page.goto(URL, { waitUntil: 'load', timeout: 30000 });
  await page.screenshot({ path: OUT, fullPage: true });
  console.log('截图写入', OUT);
} finally {
  await browser.close();
}
