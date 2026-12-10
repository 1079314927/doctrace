// 截取表格 HTML 渲染结果，供与原表并排对照
import puppeteer from 'puppeteer-core';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const URL = 'file:///D:/Code/doctrace-spike/out/render-p19-p18.html';
const OUT = 'out/render-p19-p18.png';

const browser = await puppeteer.launch({
  executablePath: EDGE,
  headless: true,
  args: ['--no-sandbox', '--disable-gpu'],
  defaultViewport: { width: 960, height: 900, deviceScaleFactor: 2 },
});

try {
  const page = await browser.newPage();
  await page.goto(URL, { waitUntil: 'load', timeout: 30000 });
  await page.screenshot({ path: OUT, fullPage: true });
  console.log('截图写入', OUT);
} finally {
  await browser.close();
}
