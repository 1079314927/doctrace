// 用本机 Edge + puppeteer-core 打开 R4 验证页，等渲染完成再截图
import puppeteer from 'puppeteer-core';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const URL = 'http://127.0.0.1:8765/scripts/r4.html?p=2&draw=1';
const OUT = 'results/r4-highlight.png';

const browser = await puppeteer.launch({
  executablePath: EDGE,
  headless: true,
  args: ['--no-sandbox', '--disable-gpu'],
  defaultViewport: { width: 900, height: 1700, deviceScaleFactor: 1 },
});

try {
  const page = await browser.newPage();
  page.on('console', (m) => console.log('[console]', m.text()));
  page.on('pageerror', (e) => console.log('[pageerror]', e.message));

  console.log('打开', URL);
  await page.goto(URL, { waitUntil: 'load', timeout: 60000 });
  console.log('页面 load 完成，等渲染…');

  await page.waitForFunction('window.__done === true', { timeout: 150000 });
  const status = await page.evaluate(() => window.__status || '(无状态)');
  console.log('--- 状态行 ---');
  console.log(status);

  await page.screenshot({ path: OUT, fullPage: true });
  console.log('--- 截图已写入', OUT, '---');
} finally {
  await browser.close();
}
