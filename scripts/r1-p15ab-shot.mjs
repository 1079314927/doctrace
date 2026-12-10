import puppeteer from 'puppeteer-core';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const OUT = 'out/p15-ab.png';

const browser = await puppeteer.launch({
  executablePath: EDGE,
  headless: true,
  args: ['--no-sandbox', '--disable-gpu'],
  defaultViewport: { width: 1780, height: 1200, deviceScaleFactor: 1.6 },
});

try {
  const page = await browser.newPage();
  await page.goto('file:///D:/Code/doctrace-spike/out/p15-ab.html', { waitUntil: 'load', timeout: 30000 });
  await page.screenshot({ path: OUT, fullPage: true });
  console.log('截图写入', OUT);
} finally {
  await browser.close();
}
