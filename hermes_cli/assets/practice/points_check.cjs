const assert = require('node:assert/strict')
;(async () => {
  const browser = await require('playwright').chromium.launch({ executablePath: '/chrome/chrome-headless-shell' })
  try {
    const page = await browser.newPage({ viewport: { width: 375, height: 760 }, hasTouch: true })
    page.setDefaultTimeout(2500)
    await page.goto(require('node:url').pathToFileURL(__dirname + '/marks.html').href)
    const questions = ['3 × 4', '6 × 7', '0 × 9']
    const groups = page.locator('fieldset')
    assert.equal(await groups.count(), 3)
    const group = i => groups.filter({ has: page.getByText(questions[i], { exact: true }) })
    const choice = (i, name) => group(i).getByRole('radio', { name, exact: true })
    const label = (i, name) => group(i).getByText(name, { exact: true })
    for (const [i, answers] of [['12', '15'], ['42', '48'], ['0', '9']].entries()) {
      assert.equal(await group(i).getByRole('radio').count(), 3)
      for (const name of ['Skip', ...answers]) {
        await label(i, name).waitFor({ state: 'visible' })
        assert.equal(await choice(i, name).count(), 1)
      }
    }
    async function check(correct, attempted, remaining, best, retry = 'none', wrong = '') {
      const visible = text => page.locator('section:visible').getByText(text, { exact: true }).waitFor({ state: 'visible' })
      await visible(correct + ' correct · ' + attempted + ' attempted')
      await visible(remaining ? 'Still to answer: ' + remaining : 'All answered')
      const result = page.locator('[role=status] > section:visible')
      assert.equal(await result.count(), 1)
      for (const [selector, expected] of [['.streak', 'Best streak: ' + best], ['.retry-items', 'Retry: ' + retry]]) {
        const field = result.locator(selector + ':visible')
        assert.equal(await field.count(), 1)
        assert.equal(await field.innerText(), expected)
      }
      if (wrong) await visible('Try again: ' + wrong)
      else assert.doesNotMatch(await page.locator('body').innerText(), /Try again:/)
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= 375), 'horizontal overflow')
    }
    await check(0, 0, '1, 2, 3', 0)
    await label(1, '42').tap()
    await check(1, 1, '1, 3', 1)
    await label(2, '0').tap()
    await check(2, 2, '1', 2)
    await label(0, '15').tap()
    await check(2, 3, '', 2, '1', '3 × 4')
    await label(2, '9').tap()
    await check(1, 3, '', 1, '1, 3', '3 × 4, 0 × 9')
    await label(2, '0').tap()
    await label(0, 'Skip').tap()
    await check(2, 2, '1', 2)
    await choice(0, 'Skip').focus()
    await page.keyboard.press('ArrowRight')
    assert.ok(await choice(0, '12').isChecked())
    await check(3, 3, '', 3)
    await label(1, '48').tap()
    await check(2, 3, '', 1, '2', '6 × 7')
    await label(1, 'Skip').tap()
    await check(2, 2, '2', 1)
    await label(1, '42').tap()
    await check(3, 3, '', 3)
    // Traverse all triples with one real radio change per transition.
    let cases=[[]]
    for(let n=0;n<3;n++){
      cases=[0,1,2].flatMap(x=>(x===1?[...cases].reverse():cases).map(row=>[x,...row]))
    }
    assert.equal(new Set(cases.map(row=>row.join(''))).size,27)
    let previous=[1,1,1]
    for(const picks of cases){
      for(let i=0;i<3;i++){
        if(picks[i]!==previous[i]) await page.locator('#q'+i+'-'+picks[i]).check()
      }
      const selected=await page.locator('input:checked').evaluateAll(nodes=>nodes.map(n=>n.id))
      assert.deepEqual(selected,picks.map((x,i)=>'q'+i+'-'+x))
      previous=picks
      const expected=picks.reduce((sum,x)=>sum+[0,2,-1][x],0)
      const output=page.locator('[role=status] section:visible .points')
      assert.equal(await output.innerText(),'Points: '+expected+' / 6')
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=375))
    }
    console.log('All 27 scores passed, including -3 and 6')
    console.log('375px marks passed touch, zero, wrong, skip, keyboard correction and overflow checks')
  } finally {
    await browser.close()
  }
})()
