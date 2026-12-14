import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { guide, patch, state } from './sample.mjs'
import { diagrams } from './diagrams.mjs'

const output = (name) => join(process.env.TAB_OUT, 'docs', name + '.png')
const html = readFileSync('src/runweld/ui/dashboard.html', 'utf8')
const scripts = new Map()
for (const [, url] of html.matchAll(/<script src="(https:[^"]+)"/g)) {
  scripts.set(new URL(url).href, execFileSync('curl', ['-fsSL', '--retry', '2', '--max-time', '30', url]))
}

export default async ({ page: tab }) => {
  const browser = tab.context().browser()
  const errors = []
  for (const theme of ['light', 'dark']) {
    const page = await browser.newPage({ deviceScaleFactor: 2, timezoneId: 'UTC', locale: 'en-US' })
    page.setDefaultTimeout(7000)
    page.on('pageerror', (error) => errors.push(error.message))
    await page.addInitScript((theme) => localStorage.setItem('runweld-theme', theme), theme)
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url())
      if (scripts.has(url.href)) return route.fulfill({ contentType: 'text/javascript', body: scripts.get(url.href) })
      switch (url.pathname) {
        case '/':
          return route.fulfill({ contentType: 'text/html', body: html })
        case '/api/state':
          return route.fulfill({ json: state })
        case '/api/tools':
          return route.fulfill({ json: {} })
        case '/api/commit':
          return route.fulfill({ contentType: 'text/plain', body: patch })
        case '/api/evidence':
          return route.fulfill({ json: { text: guide } })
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
      if (name === 'build' || name === 'human-gate') {
        assert.equal(await page.locator('.stage-step-label').first().innerText(), 'Clarify')
        const clipped = await page
          .locator('.stage-step-label')
          .evaluateAll((nodes) => nodes.filter((el) => el.scrollWidth > el.clientWidth).map((el) => el.textContent))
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
    await open(project, 1320, 1100)
    await page
      .getByRole('link', { name: /Report search/ })
      .first()
      .waitFor()
    await page.getByRole('button', { name: 'Table', exact: true }).click()
    await page.getByRole('button', { name: /Archive 2/ }).click()
    await capture('tasks')
    await open(project + '&task=report-search', 1520, 800)
    await page.getByRole('button', { name: /P3 .*Tag matching/ }).click()
    const commit = page.getByRole('button', { name: /P3 c8a174b0/ })
    await commit.waitFor()
    await capture('build')
    await page.setViewportSize({ width: 1280, height: 680 })
    await commit.click()
    await page.getByRole('tab', { name: /src\/search\/tags.py/ }).waitFor()
    await capture('diff')
    await open(project + '&task=csv-export', 1320, 715)
    await page.getByText('Check the CSV export', { exact: true }).waitFor()
    await capture('human-gate')
    await page.close()
  }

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
  writeFileSync(join(process.env.TAB_OUT, 'complete'), '')
}
