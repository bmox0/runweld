import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { buildFinalReport, evidenceByTask, guide, inboxStatus, patch, retroReport, state } from './sample.mjs'
import { diagrams } from './diagrams.mjs'

const output = (name) => join(process.env.TAB_OUT, 'assets', name + '.png')
const html = readFileSync('src/runweld/ui/dashboard.html', 'utf8')

async function renderMockShot(browser, markup) {
  const page = await browser.newPage({ viewport: { width: 640, height: 380 }, deviceScaleFactor: 2 })
  await page.setContent(markup)
  const buf = await page.screenshot({ type: 'png' })
  await page.close()
  return buf
}

const finalShotHtml = `<!doctype html><meta charset="utf-8"><style>
  * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif; }
  body { margin: 0; background: #f8f7f4; color: #1f1b24; padding: 24px; }
  .card { background: #fff; border: 1px solid #e3e0d8; border-radius: 12px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,.04); }
  .bar { display: flex; align-items: center; justify-content: space-between; padding: 14px 18px; border-bottom: 1px solid #ece9e2; }
  .title { font-weight: 650; font-size: 16px; }
  .btn { font-size: 12px; font-weight: 560; padding: 5px 10px; border-radius: 7px; border: 1px solid #d7d2c8; background: #faf9f6; color: #433c4c; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th { text-align: left; padding: 10px 16px; font-weight: 600; color: #5b5365; background: #faf9f6; border-bottom: 1px solid #ece9e2; }
  th.moved { background: #eef4ff; color: #2452a6; }
  td { padding: 11px 16px; border-bottom: 1px solid #f2f0ea; }
  .pill { display: inline-block; font-size: 11px; padding: 2px 8px; border-radius: 99px; background: #e8f5ee; color: #1f6b45; font-weight: 600; }
  .pill.draft { background: #fef3d9; color: #8c5a00; }
</style><div class="card">
  <div class="bar"><span class="title">Reports · Custom column order</span><span class="btn">Reset columns</span></div>
  <table>
    <thead><tr><th>Report</th><th class="moved">⋮⋮ Owner</th><th>Status</th><th>Updated</th></tr></thead>
    <tbody>
      <tr><td><strong>Q4 Revenue Summary</strong></td><td>Alex Rivera</td><td><span class="pill">Published</span></td><td>2026-12-11</td></tr>
      <tr><td><strong>Regional Retention</strong></td><td>Priya Nair</td><td><span class="pill">Published</span></td><td>2026-12-10</td></tr>
      <tr><td><strong>Pipeline Forecast</strong></td><td>Alex Rivera</td><td><span class="pill draft">Draft</span></td><td>2026-12-09</td></tr>
      <tr><td><strong>Support SLA Digest</strong></td><td>Sam Chen</td><td><span class="pill">Published</span></td><td>2026-12-08</td></tr>
    </tbody>
  </table>
</div>`

const protoShotHtml = `<!doctype html><meta charset="utf-8"><style>
  * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif; }
  body { margin: 0; background: #f4f3ef; color: #342d3b; padding: 24px; }
  .frame { background: #fffefa; border: 2px dashed #b9b2c2; border-radius: 12px; padding: 18px; }
  .top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
  .h { font-weight: 650; font-size: 15px; }
  .tag { font-size: 11px; padding: 3px 8px; border-radius: 6px; background: #ece8f3; color: #4c415a; font-weight: 600; }
  .cols { display: grid; grid-template-columns: 1.4fr 1fr 1fr 1fr; gap: 8px; margin-bottom: 12px; }
  .col { padding: 9px 10px; border: 1.5px solid #cbc5d4; border-radius: 8px; font-size: 12px; font-weight: 600; background: #faf8f4; }
  .col.drag { border-color: #3b6fd8; background: #eef4ff; color: #2452a6; }
  .row { height: 28px; border-radius: 6px; background: #efede8; margin-top: 8px; }
</style><div class="frame">
  <div class="top"><span class="h">Prototype · Drag-and-drop table headers</span><span class="tag">Reset columns</span></div>
  <div class="cols">
    <div class="col">Report</div>
    <div class="col drag">⋮⋮ Owner ⇄</div>
    <div class="col">Status</div>
    <div class="col">Updated</div>
  </div>
  <div class="row"></div><div class="row"></div><div class="row"></div><div class="row"></div>
</div>`

export default async ({ page: tab, step }) => {
  const browser = tab.context().browser()
  const finalShot = await renderMockShot(browser, finalShotHtml)
  const protoShot = await renderMockShot(browser, protoShotHtml)
  const finalReport = buildFinalReport(finalShot.toString('base64'), protoShot.toString('base64'))
  const errors = []

  for (const theme of ['light', 'dark']) {
    await step(`render ${theme} UI screenshots`, async () => {
      const page = await browser.newPage({ deviceScaleFactor: 2, timezoneId: 'UTC', locale: 'en-US' })
    page.setDefaultTimeout(7000)
    page.on('pageerror', (error) => errors.push(error.message))
    await page.addInitScript((theme) => localStorage.setItem('runweld-theme', theme), theme)
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url())
      switch (url.pathname) {
        case '/':
          return route.fulfill({ contentType: 'text/html', body: html })
        case '/vendor/vue.global.prod.js':
          return route.fulfill({ contentType: 'application/javascript', path: 'src/runweld/ui/vendor/vue.global.prod.js' })
        case '/api/state':
          return route.fulfill({ json: state })
        case '/api/tools':
          return route.fulfill({ json: {} })
        case '/api/inbox/status':
          return route.fulfill({ json: inboxStatus })
        case '/api/task/evidence': {
          const taskId = url.searchParams.get('task') || ''
          return route.fulfill({ json: { evidence: evidenceByTask[taskId] || {} } })
        }
        case '/api/task/final-report':
          return route.fulfill({ json: finalReport })
        case '/api/commit':
          return route.fulfill({ contentType: 'text/plain', body: patch })
        case '/api/evidence': {
          if (url.searchParams.get('view') === 'image') {
            return route.fulfill({ contentType: 'image/png', body: finalShot })
          }
          const id = url.searchParams.get('id') || ''
          return route.fulfill({ json: { text: id === 'finish:report.md' ? retroReport : guide } })
        }
        default:
          errors.push(url.href)
          return route.abort()
      }
    })
    const open = async (path, width, height) => {
      await page.setViewportSize({ width, height })
      await page.goto('http://runweld.test/' + path)
    }
    const capture = async (name) => {
      await page.mouse.move(1, 1)
      await page.evaluate(() => document.fonts.ready)
      assert.equal(await page.locator('html').getAttribute('data-theme'), theme)
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
      assert.doesNotMatch(await page.locator('body').innerText(), /\/(Users|home)\//)
      if (name === 'build' || name === 'human-gate' || name === 'finish') {
        const labels = page.locator('.stages-rail .stage-btn .stage-name')
        assert.equal(await labels.first().innerText(), 'Clarify')
        const clipped = await labels.evaluateAll((nodes) =>
          nodes.filter((el) => el.scrollWidth > el.clientWidth).map((el) => el.textContent),
        )
        assert.deepEqual(clipped, [])
      }
      assert.deepEqual(errors, [], errors.join(' '))
      await page.screenshot({ path: output('ui/' + name + '-' + theme), animations: 'disabled' })
      console.log(theme, name)
    }

    await open('', 1320, 910)
    await page
      .getByRole('link', { name: /Journal/ })
      .first()
      .waitFor()
    await page.locator('.filter-chip').filter({ hasText: 'Running' }).click()
    await page.locator('.factory-group-head').last().waitFor()
    await capture('projects')

    const project = '?project=work%2Freports'
    await open(project, 1320, 1420)
    await page
      .getByRole('link', { name: /Report search/ })
      .first()
      .waitFor()
    await page.getByRole('button', { name: 'Table', exact: true }).click()
    await page.getByRole('button', { name: /Archive 2/ }).click()
    await page.evaluate(() => window.scrollTo(0, 0))
    await capture('tasks')

    await open(project + '&task=report-search', 1520, 860)
    const p3Card = page.locator('.build-phase-card').filter({ hasText: 'Tag matching' })
    await p3Card.waitFor()
    await p3Card.click()
    const commit = page.locator('.commit-btn').filter({ hasText: 'c8a174b' }).first()
    await commit.waitFor()
    assert.equal(await page.locator('.phase-popover').count(), 0)
    await capture('build')

    await page.setViewportSize({ width: 1280, height: 680 })
    await commit.click()
    await page.locator('.diff-file-head .diff-file-path', { hasText: 'src/search/tags.py' }).waitFor()
    await capture('diff')

    await open(project + '&task=csv-export', 1320, 820)
    await page.getByText('Check the CSV export', { exact: true }).waitFor()
    await capture('human-gate')

    await open(project + '&task=column-preferences', 1400, 1460)
    await page.getByRole('heading', { name: 'Build Report', exact: true }).waitFor()
    await page.getByRole('button', { name: /Final Shots/ }).waitFor()
    await page.locator('.shot-gallery img').first().waitFor()
    await capture('finish')

      await page.close()
    })
  }

  await step('render workflow diagrams', async () => {
    for (const [name, svg] of Object.entries(diagrams)) {
      const [, w, h] = svg.match(/viewBox="0 0 (\d+) (\d+)"/)
      const page = await browser.newPage({ viewport: { width: Number(w), height: Number(h) } })
      await page.setContent('<body style="margin:0">' + svg + '</body>')
      const overflow = await page.locator('text').evaluateAll((nodes) =>
        nodes
          .filter((node) => {
            const box = node.getBoundingClientRect()
            const parent = node.parentElement.querySelector('.box')
            const bounds =
              parent && node.parentElement.tagName === 'g'
                ? parent.getBoundingClientRect()
                : node.ownerSVGElement.getBoundingClientRect()
            return box.left < bounds.left || box.right > bounds.right || box.top < bounds.top || box.bottom > bounds.bottom
          })
          .map((node) => node.textContent),
      )
      assert.deepEqual(overflow, [], name + ' overflow: ' + overflow)
      await page.screenshot({ path: output(name) })
      await page.close()
      console.log(name)
    }
  })
  writeFileSync(join(process.env.TAB_OUT, 'complete'), '')
}
