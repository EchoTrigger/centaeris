import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, realpath, rm, writeFile } from 'node:fs/promises';
import { dirname, basename, join } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { createServer } from 'vite';
import { previewPdf } from '../fixtures/preview-pdf.js';
import { runBrowser, waitFor } from './browserHarness.mjs';

test('Session switching keeps actual sidebar DOM and focus while cached text restores', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root: fileURLToPath(new URL('../..', import.meta.url)), server: { port: 0, strictPort: false, host: '127.0.0.1' } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html?favorites=1`, { width: 1280, height: 900 }, profile, async ({ evaluate, frame, press, send }) => {
      await waitFor(() => evaluate('window.sessionNavigationFixture?.ready()'), 'actual workspace route');
      await evaluate("sessionNavigationFixture.hydrate('session-4')");
      await waitFor(() => evaluate("document.body.textContent.includes('Readable session-4')"), 'first readable conversation');
      await evaluate(`(() => {
        const scroll = document.querySelector('.workPrimaryNav');
        const row = scroll.querySelector('a[href$="/library"]');
        row.focus({preventScroll:true});
        window.retainedNavigation = {scroll, row, changes:0, blank:false};
        const observer = new MutationObserver(records => { retainedNavigation.changes += records.filter(record=>record.type==='childList').length; });
        observer.observe(scroll,{subtree:true,childList:true});
        window.navigationObserver=observer;
        window.observeNavigationFrame=()=> { retainedNavigation.blank ||= !document.querySelector('.workPrimaryNav a[href$="/library"]'); requestAnimationFrame(observeNavigationFrame); };
        requestAnimationFrame(observeNavigationFrame);
      })()`);
      await evaluate("sessionNavigationFixture.navigate('session-5')");
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-5')"), 'next Session transport');
      await frame();
      await evaluate("sessionNavigationFixture.hydrate('session-5')");
      await waitFor(() => evaluate("document.body.textContent.includes('Readable session-5')"), 'next conversation');
      await evaluate("sessionNavigationFixture.repeatNavigation('session-5'); sessionNavigationFixture.live('session-5')");
      await frame();
      const changesBefore = await evaluate('retainedNavigation.changes');
      await evaluate("sessionNavigationFixture.navigate('session-4')");
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-4')"), 'cached Session transport');
      await frame();
      const state = await evaluate(`({ sameScroll:retainedNavigation.scroll===document.querySelector('.workPrimaryNav'),
        sameRow:retainedNavigation.row===document.querySelector('.workPrimaryNav a[href$="/library"]'),
        focused:document.activeElement===retainedNavigation.row, blank:retainedNavigation.blank,
        cached:document.body.textContent.includes('Readable session-4'), changes:retainedNavigation.changes,
        listReads:sessionNavigationFixture.requests.filter(path=>path==='/api/workspaces/workspace/sessions').length,
        projectReads:sessionNavigationFixture.requests.filter(path=>path.endsWith('/session-projects')).length,
        failures:sessionNavigationFixture.failures })`);
      assert.deepEqual(state, { sameScroll:true,sameRow:true,focused:true,blank:false,cached:true,
        changes:changesBefore,listReads:1,projectReads:1,failures:[] });
      assert.equal(state.changes,changesBefore,'selection does not rebuild directory contents');

      const switches = await evaluate(`(async () => {
        const results = [];
        for (let index=0; index<50; index++) {
          const id = index%2===0 ? 'session-5' : 'session-4';
          const other = index%2===0 ? 'session-4' : 'session-5';
          const start = performance.now();
          await sessionNavigationFixture.navigate(id);
          // The second animation frame bounds a completed readable paint;
          // this measures the rendered view rather than the navigation receipt.
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
          results.push({milliseconds:performance.now()-start,
            readable:document.body.textContent.includes('Readable '+id),
            crossed:document.body.textContent.includes('Readable '+other),
            same:retainedNavigation.scroll===document.querySelector('.workPrimaryNav') && retainedNavigation.row===document.querySelector('.workPrimaryNav a[href$="/library"]'),
            focused:document.activeElement===retainedNavigation.row });
        }
        return {results,changes:retainedNavigation.changes,blank:retainedNavigation.blank,
          reads:sessionNavigationFixture.requests.filter(path=>path==='/api/workspaces/workspace/sessions'||path.endsWith('/session-projects')).length};
      })()`);
      assert.equal(switches.results.length,50);
      assert.ok(switches.results.every(item=>item.readable && !item.crossed && item.same && item.focused));
      const timings = switches.results.map(item=>item.milliseconds).sort((left,right)=>left-right);
      const p95 = timings[Math.ceil(timings.length*0.95)-1];
      assert.ok(p95<=100,`cached first readable paint upper-bound p95 ${p95.toFixed(2)}ms exceeds 100ms`);
      assert.equal(switches.changes,0); assert.equal(switches.blank,false); assert.equal(switches.reads,2);
      console.info(JSON.stringify({cachedSwitches:50,firstReadablePaintUpperBoundP95Ms:p95,directoryChildListChanges:switches.changes}));
      await evaluate('navigationObserver.disconnect()');

      await evaluate('sessionNavigationFixture.library()');
      await waitFor(() => evaluate("document.body.textContent.includes('Navigation library')"), 'library route');
      await evaluate('sessionNavigationFixture.preferences()');
      await waitFor(() => evaluate("Boolean(document.querySelector('.workspaceSettingsSections'))"), 'settings navigation');
      await evaluate('sessionNavigationFixture.back()');
      await waitFor(() => evaluate("Boolean(document.querySelector('.workPrimaryNav'))"), 'restored conversation navigation');
      await frame();
      assert.equal(await evaluate("document.querySelector('.workPrimaryNav [aria-current=page]')?.textContent.trim()"), 'Library');
      await evaluate('sessionNavigationFixture.back()');
      await waitFor(() => evaluate("sessionNavigationFixture.pathname().endsWith('/session-4') && document.querySelector('.workPrimaryNav [aria-current=page]')?.textContent.trim()==='Agent'"), 'selected Session after Back');
      await evaluate("document.querySelector('.workspaceSidebarToggle').click()");
      await waitFor(() => evaluate("document.querySelector('.workspaceSidebarToggle').getAttribute('aria-expanded')==='false'"), 'desktop sidebar hidden');
      await evaluate('window.navigationBeforeReload=true');
      await send('Page.reload', { ignoreCache: true });
      await waitFor(() => evaluate('!window.navigationBeforeReload && window.sessionNavigationFixture?.ready()').catch(() => false), 'fresh workspace after reload');
      assert.equal(await evaluate("document.querySelector('.workspaceSidebarToggle').getAttribute('aria-expanded')"), 'false');
      await evaluate("document.querySelector('.workspaceSidebarToggle').click()");
      await waitFor(() => evaluate("document.querySelector('.workspaceSidebarToggle').getAttribute('aria-expanded')==='true'"), 'desktop sidebar restored');
      await evaluate("document.querySelector('.workPrimaryNav a[href$=library]').focus()");
      await press('Enter');
      await waitFor(() => evaluate("sessionNavigationFixture.pathname().endsWith('/library')"), 'native keyboard opens library');

      await evaluate('sessionNavigationFixture.trash()');
      await waitFor(()=>evaluate("Boolean(document.querySelector('[aria-label=\"Permanently delete Deleted material\"]'))"),'Recently Deleted material');
      await evaluate(`(() => { window.purgeOpener=document.querySelector('[aria-label="Permanently delete Deleted material"]'); purgeOpener.focus(); })()`);
      await press('Enter');
      await waitFor(()=>evaluate("Boolean(document.querySelector('[role=\"dialog\"]'))"),'permanent deletion confirmation');
      const dialog = await evaluate(`(() => { const panel=document.querySelector('[role="dialog"]'), style=getComputedStyle(panel); return {
        title:panel.querySelector('h2').textContent, focused:panel.contains(document.activeElement),
        borders:[style.borderTopWidth,style.borderRightWidth,style.borderBottomWidth,style.borderLeftWidth] }; })()`);
      assert.equal(dialog.title,'Permanently delete this material?'); assert.equal(dialog.focused,true);
      assert.ok(dialog.borders.every(width=>width==='0px'),'Recently Deleted confirmation has no panel outline');
      if (process.env.NAVIGATION_SCREENSHOT_PATH) {
        const shot=await send('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
        await writeFile(process.env.NAVIGATION_SCREENSHOT_PATH,Buffer.from(shot.data,'base64'));
      }
      await press('Escape');
      await waitFor(()=>evaluate("!document.querySelector('[role=\"dialog\"]')"),'cancelled confirmation');
      assert.equal(await evaluate('document.activeElement===purgeOpener'),true,'cancel returns keyboard focus to the initiating action');
      assert.deepEqual(await evaluate('sessionNavigationFixture.failures'),[]);
    });
  } finally {
    await server.close();
    const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir())); assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive:true, force:true });
  }
});

test('Session information docks beside chat, floats over messages during preview and restores its disclosure', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root: fileURLToPath(new URL('../..', import.meta.url)), server: { port: 0, host: '127.0.0.1' } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html`, { width: 1650, height: 825, reduced: true }, profile, async ({ evaluate, frame, send, press }) => {
      await waitFor(() => evaluate('window.sessionNavigationFixture?.ready()'), 'workspace route');
      await evaluate("sessionNavigationFixture.hydrate('session-4')");
      await waitFor(() => evaluate("document.body.textContent.includes('Readable session-4')"), 'conversation');
      await evaluate(`window.reviewPdf = ${JSON.stringify(previewPdf().toString('ascii'))}`);
      await evaluate(() => {
        const fetch = window.fetch;
        window.fetch = async (input, options) => {
          const url = new URL(input.url ?? input, location.href);
          const sessionId = 'session-4';
          if (url.pathname.endsWith('/context-usage')) return Response.json({ schema: 'session.context_usage.v1', sessionId,
            contextUsage: { usedTokens: 233000, maxContextTokens: 272000, updatedAt: 1800000000000, isCompacting: false, breakdown: {
              messageTokens: 165000, systemToolTokens: 11000, systemPromptTokens: 10000, skillsTokens: 4000,
              mcpToolTokens: 10000, mcpTools: [{ name: 'lookup', providerId: 'docs', tokens: 10000 }],
              autoCompactBufferTokens: 33000, freeSpaceTokens: 39000,
            } } });
          if (url.pathname.endsWith('/outputs')) {
            const first = !url.searchParams.has('cursor');
            const files = first ? ['demo.txt', 'very-long-file-name-'.repeat(4) + 'figure.png', 'review.pdf', 'overview.md', 'table.csv'] : ['extra.zip'];
            return Response.json({ sessionId, nextCursor: first ? 'next' : null,
              outputs: files.map(filename => {
                const id = filename.split('.')[0];
                return { artifactRef: 'artifact:' + id, filename, downloadUrl: '/api/artifacts/' + id + '/download',
                  publishedAt: '2026-11-07T17:23:00+00:00' };
              }) });
          }
          if (url.pathname === '/api/artifacts/demo/download') return new Response('File contents', { headers: { 'Content-Type': 'text/plain', 'Content-Length': '13' } });
          if (url.pathname === '/api/artifacts/review/download') {
            const body = window.reviewPdf;
            return new Response(body, { headers: { 'Content-Type': 'application/pdf', 'Content-Length': String(body.length) } });
          }
          return fetch(input, options);
        };
        document.querySelector('button[aria-label="Session information"]').click();
      });
      await waitFor(() => evaluate("document.body.textContent.includes('74% used') && document.querySelector('button[title=\"demo.txt\"]') !== null"), 'usage excluding reserved space and first output');
      const measure = () => evaluate(() => {
        const panel = document.querySelector('aside[aria-label="Session information"]');
        const rect = panel.getBoundingClientRect();
        const bounds = panel.parentElement.getBoundingClientRect();
        const composer = document.querySelector('textarea').closest('form').getBoundingClientRect();
        const trigger = document.querySelector('button[aria-label="Session information"]').getBoundingClientRect();
        return { width: rect.width, right: bounds.right - rect.right, bottom: bounds.bottom - rect.bottom,
          gap: composer.top - rect.bottom, chatCenter: (bounds.left + rect.left) / 2,
          center: (composer.left + composer.right) / 2, expanded: panel.querySelector('details').open,
          overflows: panel.scrollWidth > panel.clientWidth, triggerOffset: bounds.right - trigger.right };
      });
      const docked = await measure();
      assert.ok(docked.width >= 300 && docked.width <= 320 && docked.right === 0 && docked.bottom === 0, JSON.stringify(docked));
      assert.ok(Math.abs(docked.center - docked.chatCenter) < 2 && !docked.overflows);
      assert.ok(await evaluate(() => {
        const panel = document.querySelector('aside[aria-label="Session information"]');
        const label = panel.querySelector('button[title$=".png"] span');
        const times = Array.from(panel.querySelectorAll('time'));
        return label.scrollWidth > label.clientWidth && times.length === 5
          && times.every(time => time.innerText && time.getBoundingClientRect().right === times[0].getBoundingClientRect().right);
      }), 'long names truncate before aligned publication times');
      await evaluate(() => {
        const panel = document.querySelector('aside[aria-label="Session information"]');
        Array.from(panel.querySelectorAll('button')).find(button => button.innerText === 'Show more').click();
      });
      await waitFor(() => evaluate('Boolean(document.querySelector(\'button[title="extra.zip"]\'))'), 'next outputs page');
      await evaluate(() => {
        const panel = document.querySelector('aside[aria-label="Session information"]');
        panel.querySelector('summary').click();
        panel.querySelector('button[title="demo.txt"]').click();
      });
      await waitFor(() => evaluate("document.body.textContent.includes('File contents')"), 'preview');
      await waitFor(() => evaluate(() => document.querySelector('button[aria-label="Hide right sidebar"]').getBoundingClientRect().right > innerWidth - 32), 'preview toggle remains at the far right');
      await frame();
      const floating = await measure();
      assert.ok(floating.expanded && floating.right === 8 && floating.gap >= 7 && !floating.overflows, JSON.stringify(floating));
      assert.ok(floating.triggerOffset >= 0 && floating.triggerOffset < 22, JSON.stringify(floating));
      await evaluate(() => document.querySelector('button[aria-label="Close demo.txt"]').click());
      await waitFor(async () => (await measure()).center === docked.center, 'preview close transition');
      assert.deepEqual(await measure(), { ...docked, expanded: true });
      await waitFor(() => evaluate(() => document.activeElement.title === "demo.txt" && Boolean(document.querySelector('button[title="extra.zip"]'))),
        'preview focus returns to the file without resetting pagination');

      await evaluate(() => document.querySelector('button[title="review.pdf"]').click());
      await waitFor(() => evaluate(() => Boolean(document.querySelector('iframe[title="review.pdf"]'))), 'PDF preview');
      await frame();
      const previewBounds = () => evaluate(() => {
        const { left, top, width, height } = document.querySelector('aside[aria-label="File preview"]').getBoundingClientRect();
        return { left, width, y: top + height / 2 };
      });
      for (const [offset, delta] of [[-3, -90], [3, 90]]) {
        const { left, width, y } = await previewBounds();
        const x = left + offset;
        await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y });
        await frame();
        await send('Input.dispatchMouseEvent', { type: 'mousePressed', button: 'left', buttons: 1, clickCount: 1, x, y });
        await frame();
        await send('Input.dispatchMouseEvent', { type: 'mouseMoved', button: 'left', buttons: 1, x: x + delta, y });
        await frame();
        const dragged = await previewBounds();
        await send('Input.dispatchMouseEvent', { type: 'mouseReleased', button: 'left', clickCount: 1, x: x + delta, y });
        assert.ok(Math.abs(dragged.width - width + delta) <= 1, JSON.stringify({ offset, delta, width, dragged }));
      }
      await frame();
      assert.ok(await evaluate(() => {
        const pdf = document.querySelector('iframe[title="review.pdf"]');
        const rect = pdf.getBoundingClientRect();
        return document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2) === pdf;
      }), 'PDF receives pointer input again after releasing the divider');
      const beforeKey = await previewBounds();
      await evaluate(() => document.querySelector('[aria-label="Resize preview panel"]').focus());
      await press('ArrowLeft');
      assert.equal((await previewBounds()).width, beforeKey.width + 16);
      await evaluate(() => document.querySelector('button[aria-label="Close review.pdf"]').click());
      await waitFor(async () => (await measure()).center === docked.center, 'chat recenters after PDF preview');
      await evaluate(() => document.querySelector('button[aria-label="Hide sidebar"]').click());
      await waitFor(async () => (await measure()).center < docked.center - 90, 'chat expands into the hidden sidebar');
      await evaluate(() => document.querySelector('button[aria-label="Show sidebar"]').click());
      await waitFor(async () => (await measure()).center === docked.center, 'sidebar reopens beside chat');

      await send("Emulation.setDeviceMetricsOverride", { width: 390, height: 740, deviceScaleFactor: 1, mobile: true });
      await frame();
      const narrow = await measure();
      assert.ok(narrow.right === 8 && narrow.gap >= 7 && !narrow.overflows, JSON.stringify(narrow));
      await evaluate(() => document.querySelector('button[aria-label="Session information"]').click());
      await frame();
      assert.equal(await evaluate(() => document.querySelector('aside[aria-label="Session information"]') === null), true);
    });
  } finally {
    await server.close();
    const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir()));
    assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive: true, force: true });
  }
});

test('mobile workspace menu opens Settings and restores the conversation on return', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root: fileURLToPath(new URL('../..', import.meta.url)), server: { port: 0, host: '127.0.0.1' } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html`,
      { width: 390, height: 844, reduced: true }, profile, async ({ evaluate, frame }) => {
        await waitFor(() => evaluate('window.sessionNavigationFixture?.ready()'), 'mobile conversation');
        await evaluate("document.querySelector('button[aria-label=\"Show sidebar\"]').click()");
        await waitFor(() => evaluate("Boolean(document.querySelector('dialog[open]'))"), 'workspace drawer');
        await evaluate("document.querySelector('dialog[open] button[aria-haspopup=\"menu\"]').click()");
        const settingsLink = "document.querySelector('dialog[open] a[href$=\"/settings/preferences\"]')";
        await waitFor(() => evaluate(`Boolean(${settingsLink})`), 'workspace Settings link');
        await evaluate(`${settingsLink}.click()`);
        await waitFor(() => evaluate("sessionNavigationFixture.pathname() === '/w/workspace/settings/preferences'"), 'Settings route');
        await frame();
        assert.equal(await evaluate("document.querySelector('main[aria-label=\"Preferences\"] h1')?.textContent ?? document.querySelector('h2')?.textContent"), 'Preferences');
        assert.equal(await evaluate("Boolean(document.querySelector('dialog[open]'))"), false);
        await evaluate("document.querySelector('a[href=\"/w/workspace/sessions/session-4\"]').click()");
        await waitFor(() => evaluate("sessionNavigationFixture.pathname() === '/w/workspace/sessions/session-4'"), 'original conversation');
        await waitFor(() => evaluate("document.querySelector('button[aria-label=\"Show sidebar\"]')?.getAttribute('aria-expanded') === 'false'"), 'closed drawer on return');
      });
  } finally {
    await server.close();
    const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir()));
    assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive: true, force: true });
  }
});


test('mobile drawer restores its scroll and disclosure across navigation', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root:fileURLToPath(new URL('../..',import.meta.url)),server:{port:0,strictPort:false,host:'127.0.0.1'} });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html?theme=dark&favorites=1`,
      {width:390,height:844,theme:'dark',reduced:true},profile,async({evaluate,press,send})=>{
        await waitFor(()=>evaluate('window.sessionNavigationFixture?.ready()'),'mobile workspace route');
        assert.equal(await evaluate("document.querySelector('.workspaceDrawer').open"), false);
        await evaluate("document.querySelector('button[aria-label=\"Show sidebar\"]').click()");
        await waitFor(()=>evaluate("document.querySelector('.workspaceDrawer').open"),'navigation drawer opens');
        const drawerLabels = () => evaluate("Array.from(document.querySelectorAll('.workspaceDrawer .workPrimaryNav a'), link => link.textContent.trim())");
        assert.deepEqual(await drawerLabels(), ['Agent', 'Library', 'Plugins']);
        await evaluate("document.querySelector('.workspaceDrawer .workPrimaryNav a[href$=library]').focus()");
        await press('Enter');
        await waitFor(()=>evaluate("sessionNavigationFixture.pathname().endsWith('/library')"), 'mobile keyboard opens library');
        await waitFor(()=>evaluate("!document.querySelector('.workspaceDrawer').open"),'navigation closes transient drawer');
        await evaluate("document.querySelector('button[aria-label=\"Show sidebar\"]').click()");
        await waitFor(()=>evaluate("document.querySelector('.workspaceDrawer').open"),'drawer reopens');
        assert.deepEqual(await drawerLabels(), ['Agent', 'Library', 'Plugins']);
        await press('Escape');
        await evaluate('window.navigationBeforeReload=true');
        await send('Page.reload',{ignoreCache:true});
        await waitFor(()=>evaluate('!window.navigationBeforeReload && window.sessionNavigationFixture?.ready()').catch(()=>false),'mobile reload');
        assert.equal(await evaluate("document.querySelector('.workspaceDrawer').open"), false);
        await send('Emulation.setDeviceMetricsOverride',{width:1280,height:900,deviceScaleFactor:1,mobile:false});
        await waitFor(()=>evaluate("Boolean(document.querySelector('.workspaceSidebarToggle'))"),'desktop sidebar control');
        assert.equal(await evaluate("document.querySelector('.workspaceSidebarToggle').getAttribute('aria-expanded')"),'true');
        await send('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:false});
        await waitFor(()=>evaluate("Boolean(document.querySelector('.workspaceDrawer')) && !document.querySelector('.workspaceDrawer').open"),'compact drawer remains closed');
        assert.deepEqual(await evaluate('sessionNavigationFixture.failures'), []);
      });
  } finally {
    await server.close(); const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir())); assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive: true, force: true });
  }
});


test('Recently Deleted shows both item kinds and keeps keyboard focus on a dark mobile viewport', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root: fileURLToPath(new URL('../..', import.meta.url)), server: { port: 0, strictPort: false, host: '127.0.0.1' } });
  try {
    await server.listen();
    const url = `${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html?${new URLSearchParams({ theme: 'dark', route: '/w/workspace/settings/archive?view=deleted' })}`;
    await runBrowser(url, { width: 390, height: 844, theme: 'dark', reduced: true }, profile, async ({ evaluate, press, send }) => {
      await waitFor(() => evaluate("Boolean(document.querySelector('[aria-label=\"Restore Deleted shared library\"]'))"), 'shared library in the same list');
      assert.equal(await evaluate("document.querySelector('.shTrashPage nav')"), null);
      assert.ok(await evaluate("[...document.querySelectorAll('.shTrashRow')].every(row => row.getBoundingClientRect().right <= innerWidth)"));
      for (const title of ['Deleted material', 'Deleted shared library']) {
        const selector = `[aria-label="Permanently delete ${title}"]`;
        await waitFor(() => evaluate(`Boolean(document.querySelector(${JSON.stringify(selector)}))`), `delete action for ${title}`);
        await evaluate(`(() => { window.purgeOpener = document.querySelector(${JSON.stringify(selector)}); purgeOpener.focus(); })()`);
        await press('Enter');
        await waitFor(() => evaluate("Boolean(document.querySelector('[role=\"dialog\"]'))"), 'mobile deletion confirmation');
        const result = await evaluate(`(() => {
          const panel = document.querySelector('[role="dialog"]');
          const style = getComputedStyle(panel), bounds = panel.getBoundingClientRect();
          return { theme: document.documentElement.dataset.theme, focused: panel.contains(document.activeElement),
            fits: bounds.left >= 0 && bounds.right <= innerWidth,
            borders: [style.borderTopWidth, style.borderRightWidth, style.borderBottomWidth, style.borderLeftWidth] }; })()`);
        assert.equal(result.theme, 'dark'); assert.equal(result.focused, true); assert.equal(result.fits, true);
        assert.ok(result.borders.every(width => width === '0px'));
        if (process.env.NAVIGATION_SCREENSHOT_PATH) {
          const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
          await writeFile(process.env.NAVIGATION_SCREENSHOT_PATH, Buffer.from(shot.data, 'base64'));
        }
        await press('Escape');
        await waitFor(() => evaluate("!document.querySelector('[role=\"dialog\"]')"), 'mobile cancellation');
        assert.equal(await evaluate('document.activeElement === purgeOpener'), true);
      }
      assert.deepEqual(await evaluate('sessionNavigationFixture.failures'), []);
    });
  } finally {
    await server.close(); const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir())); assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive: true, force: true });
  }
});


test('docked chat tabs preserve drafts, open one window and reserve space on settings only while needed', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root: fileURLToPath(new URL('../..', import.meta.url)), server: { port: 0, host: '127.0.0.1' } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html`, { width: 1280, height: 900 }, profile, async ({ evaluate, frame, send }) => {
      const click = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
      const padding = selector => evaluate(`parseFloat(getComputedStyle(document.querySelector(${JSON.stringify(selector)})).paddingBottom)`);
      await waitFor(() => evaluate('window.sessionNavigationFixture?.ready()'), 'workspace');
      await evaluate("sessionNavigationFixture.hydrate('session-4')");
      await waitFor(() => evaluate("document.body.textContent.includes('Readable session-4')"), 'first chat');
      const originalPadding = await padding('.workspaceWorkbench');
      await evaluate("document.querySelector('#messageDraft').focus()");
      await send('Input.insertText', { text: 'Draft for chat four' });
      await click('[aria-label="Move to toolbar"]');
      await waitFor(() => evaluate("document.querySelectorAll('[role=tab]').length === 1 && Boolean(document.querySelector('.isChatFloating'))"), 'first tab');
      const dockPadding = await padding('.workspaceWorkbench');
      assert(dockPadding > originalPadding);
      await evaluate("sessionNavigationFixture.navigate('session-5')");
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-5')"), 'second chat');
      await evaluate("sessionNavigationFixture.hydrate('session-5')");
      await waitFor(() => evaluate("document.body.textContent.includes('Readable session-5')"), 'second content');
      await evaluate("document.querySelector('#messageDraft').focus()");
      await send('Input.insertText', { text: 'Draft for chat five' });
      await click('[aria-label="Move to toolbar"]');
      await waitFor(() => evaluate("document.querySelectorAll('[role=tab]').length === 2"), 'two tabs');
      assert(await evaluate(`(() => {
        const tab = document.querySelector('.conversationTabItem:last-child [role=tab]');
        const label = tab.querySelector('span');
        return label.scrollWidth > label.clientWidth && tab.title === label.textContent
          && tab.getBoundingClientRect().width < innerWidth / 2;
      })()`), 'a long title stays bounded while its full text remains available');
      assert(await evaluate("(() => { const widths=Array.from(document.querySelectorAll('[role=tab]')).map(el=>el.getBoundingClientRect().width); return widths.length===2 && Math.abs(widths[0]-widths[1])<1; })()"), 'short and long chat titles use equal tab widths');
      await evaluate("sessionNavigationFixture.pin('session-4', true, 'session-5')");
      await evaluate("sessionNavigationFixture.navigate('session-6')");
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-6')"), 'third conversation opens');
      await evaluate("sessionNavigationFixture.hydrate('session-6')");
      await waitFor(() => evaluate("document.body.textContent.includes('Readable session-6')"), 'third conversation loaded');
      assert.equal(await evaluate("document.querySelectorAll('.workspaceChatColumn').length"), 1);
      await evaluate('sessionNavigationFixture.library()');
      await waitFor(() => evaluate("document.body.textContent.includes('Navigation library')"), 'back to library');
      await click('.conversationTabItem:first-child [role=tab]'); await frame();
      assert.equal(await evaluate("document.querySelectorAll('.workspaceChatColumn').length"), 1);
      await waitFor(() => evaluate("document.querySelector('#messageDraft').value === 'Draft for chat four'"), 'first draft restored');
      assert.equal(await evaluate("document.querySelectorAll('.isChatFloating .workspaceChatColumn').length"), 1);
      await click('.conversationTabItem:last-child [role=tab]'); await frame();
      await waitFor(() => evaluate("document.querySelector('#messageDraft').value === 'Draft for chat five'"), 'second draft restored');
      await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: false }); await frame();
      assert(await evaluate("(() => { const r = document.querySelector('.conversationDock').getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; })()"));
      await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false }); await frame();
      await click('.conversationTabItem:last-child [role=tab]');
      await waitFor(() => evaluate("!document.querySelector('.isChatFloating')"), 'minimized window');
      assert.equal(await evaluate("document.querySelectorAll('[role=tab]').length"), 2);
      await evaluate('sessionNavigationFixture.preferences()');
      await waitFor(() => evaluate("Boolean(document.querySelector('.workspaceSettingsContent'))"), 'settings');
      assert.equal(await padding('.workspaceSettingsPage'), dockPadding);
      await click('.conversationTabItem:first-child [role=tab]');
      await waitFor(() => evaluate("Boolean(document.querySelector('.isChatFloating')) && Boolean(document.querySelector('.workspaceSettingsPage'))"), 'tab opens from settings');
      assert.equal(await evaluate('sessionNavigationFixture.pathname()'), '/w/workspace/settings/preferences');
      const tabPoint = await evaluate("(() => { const r = document.querySelector('[role=tab]').getBoundingClientRect(); return { x:r.x + r.width/2, y:r.y + r.height/2 }; })()");
      for (let clickIndex = 0; clickIndex < 2; clickIndex++) {
        await send('Input.dispatchMouseEvent', { type:'mousePressed', button:'left', clickCount:1, ...tabPoint });
        await send('Input.dispatchMouseEvent', { type:'mouseReleased', button:'left', clickCount:1, ...tabPoint });
        await frame();
      }
      await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 10, y: 10 }); await frame();
      const tabStyle = () => evaluate(`(() => {
        const item = document.querySelector('.conversationTabItem');
        const title = item.querySelector('[role=tab] > span');
        const close = item.querySelector('.conversationTabClose');
        const rect = item.getBoundingClientRect();
        const closeRect = close.getBoundingClientRect();
        return { width: rect.width, x: rect.x + rect.width / 2, y: rect.y + rect.height / 2,
          closeX: closeRect.x + closeRect.width / 2, closeY: closeRect.y + closeRect.height / 2,
          closeOpacity: getComputedStyle(close).opacity, mask: getComputedStyle(title).maskImage,
          textOverflow: getComputedStyle(title).textOverflow, fullTitle: title.clientWidth >= title.scrollWidth,
          shadow: getComputedStyle(item).boxShadow, background: getComputedStyle(item).backgroundColor,
          innerBackground: getComputedStyle(item.querySelector('[role=tab]')).backgroundColor };
      })()`);
      const resting = await tabStyle();
      assert(Number(resting.closeOpacity) > 0 && Number(resting.closeOpacity) < 1); assert(resting.fullTitle);
      assert.equal(resting.shadow, 'none'); assert.equal(resting.innerBackground, 'rgba(0, 0, 0, 0)');
      await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: resting.x, y: resting.y }); await frame();
      const hovering = await tabStyle();
      assert.equal(hovering.closeOpacity, resting.closeOpacity); assert.notEqual(hovering.mask, 'none');
      assert.equal(hovering.shadow, 'none'); assert.equal(hovering.background, resting.background);
      assert.equal(hovering.textOverflow, 'clip'); assert.equal(hovering.width, resting.width);
      await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: resting.closeX, y: resting.closeY }); await frame();
      assert(Number((await tabStyle()).closeOpacity) > Number(resting.closeOpacity));
      if (process.env.NAVIGATION_SCREENSHOT_PATH) {
        const shot = await send('Page.captureScreenshot', { format: 'png' });
        await writeFile(process.env.NAVIGATION_SCREENSHOT_PATH, Buffer.from(shot.data, 'base64'));
      }

      await evaluate('sessionNavigationFixture.reports()');
      await waitFor(() => evaluate("Boolean(document.querySelector('[data-report-page]'))"), 'another standalone page');
      await click('.conversationTabItem:last-child [role=tab]');
      await waitFor(() => evaluate("document.querySelector('#messageDraft').value === 'Draft for chat five'"), 'chat on another page');
      assert.equal(await evaluate('sessionNavigationFixture.pathname()'), '/w/workspace/reports');
      assert.equal(await evaluate("document.querySelector('[aria-label=\"Report filter\"]').value"), 'Keep this filter');
      await evaluate('sessionNavigationFixture.preferences()');
      await waitFor(() => evaluate("Boolean(document.querySelector('.workspaceSettingsContent'))"), 'back to settings');
      await click('.conversationTabItem:first-child [role=tab]');
      await waitFor(() => evaluate("document.querySelector('[role=tab][aria-selected=true]')?.textContent === 'Conversation 4'"), 'first chat selected');
      await click('.conversationTabItem:last-child .conversationTabClose');
      await waitFor(() => evaluate("document.querySelectorAll('[role=tab]').length === 1"), 'inactive tab closed');
      assert(await evaluate("Boolean(document.querySelector('.isChatFloating'))"));
      await click('[aria-label="Close chat"]');
      await waitFor(() => evaluate("!document.querySelector('[role=tab]') && !document.querySelector('.isChatFloating')"), 'active window closed');
      assert.equal(await evaluate('sessionNavigationFixture.pathname()'), '/w/workspace/settings/preferences');
      assert.equal(await padding('.workspaceSettingsPage'), originalPadding);
      assert.deepEqual(await evaluate('sessionNavigationFixture.mutations'), []);
      // Closing tabs preserves the original chats; reopen one through its existing route.
      await evaluate("sessionNavigationFixture.navigate('session-5')");
      await waitFor(() => evaluate("document.querySelector('.conversationSwitcher')?.textContent.includes('Conversation 5')"), 'closed chat still available');
      await click('[aria-label="Move to toolbar"]');
      await waitFor(() => evaluate("document.querySelector('[role=tab][aria-selected=true]')?.textContent.startsWith('Conversation 5 ')"), 'reopened chat');

      await click('[aria-label="Expand chat"]');
      await waitFor(() => evaluate("!document.querySelector('[role=tab]')"), 'all expanded');
      assert.equal(await padding('.workspaceWorkbench'), originalPadding);
      await evaluate('sessionNavigationFixture.preferences()');
      await waitFor(() => evaluate("Boolean(document.querySelector('.workspaceSettingsContent'))"), 'settings without dock');
      assert.equal(await padding('.workspaceSettingsPage'), originalPadding);
      assert.deepEqual(await evaluate('sessionNavigationFixture.failures'), []);
    });
  } finally {
    await server.close(); const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir())); assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive: true, force: true });
  }
});


test('the main navigation never exposes legacy prototypes or pinned sessions', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root: fileURLToPath(new URL('../..', import.meta.url)), server: { port: 0, host: '127.0.0.1' } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html`, { width: 1280, height: 900 }, profile, async ({ evaluate, frame, send }) => {
      await waitFor(() => evaluate('window.sessionNavigationFixture?.ready()'), 'workspace');
      await evaluate("sessionNavigationFixture.hydrate('session-4')");
      await evaluate("sessionNavigationFixture.pin('session-4', true)");
      const labels = () => evaluate("Array.from(document.querySelectorAll('.workPrimaryNav a,.workPrimaryNav button'), el => el.textContent.trim())");
      await frame();
      assert.deepEqual(await labels(), ['Agent', 'Library', 'Plugins']);
      assert(await evaluate("(() => {const nav=document.querySelector('.workPrimaryNav'); return nav.scrollWidth <= nav.clientWidth;})()"), 'links fit the navigation');
      await evaluate("sessionNavigationFixture.pin('session-4', false)");
      await frame();
      assert.deepEqual(await labels(), ['Agent', 'Library', 'Plugins']);
      const previousDocument = await evaluate('performance.timeOrigin');
      await send('Page.reload', {});
      await waitFor(async () => (await evaluate('performance.timeOrigin')) !== previousDocument && await evaluate('window.sessionNavigationFixture?.ready()'), 'reload navigation');
      assert.deepEqual(await labels(), ['Agent', 'Library', 'Plugins']);
      if (process.env.NAVIGATION_SCREENSHOT_PATH) {
        const shot = await send('Page.captureScreenshot', { format: 'png' });
        await writeFile(process.env.NAVIGATION_SCREENSHOT_PATH, Buffer.from(shot.data, 'base64'));
      }
      assert.deepEqual(await evaluate('sessionNavigationFixture.failures'), []);
    });
  } finally {
    await server.close(); const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir())); assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive: true, force: true });
  }
});


test('refresh restores chat tabs, drafts and floating state without changing the page or sending messages', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'centaeris-navigation-'));
  const server = await createServer({ root: fileURLToPath(new URL('../..', import.meta.url)), server: { port: 0, host: '127.0.0.1' } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html`, { width: 1280, height: 900 }, profile, async ({ evaluate, send, frame }) => {
      const click = selector => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
      const reload = async route => {
        const previous = await evaluate('performance.timeOrigin');
        await evaluate(`(() => { const url = new URL(location.href); url.searchParams.set('route', ${JSON.stringify(route)}); history.replaceState(null, '', url); })()`);
        await send('Page.reload', {});
        await waitFor(async () => (await evaluate('performance.timeOrigin')) !== previous && await evaluate('Boolean(window.sessionNavigationFixture)'), 'new document');
      };
      await waitFor(() => evaluate('window.sessionNavigationFixture?.ready()'), 'workspace');
      await evaluate("sessionNavigationFixture.hydrate('session-4')");
      await waitFor(() => evaluate("Boolean(document.querySelector('#messageDraft'))"), 'composer');
      await evaluate("document.querySelector('#messageDraft').focus()");
      await send('Input.insertText', { text: 'Keep draft four after refresh' });
      await click('[aria-label="Move to toolbar"]');
      await evaluate("sessionNavigationFixture.navigate('session-5')");
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-5')"), 'second chat');
      await evaluate("sessionNavigationFixture.hydrate('session-5')");
      await evaluate("document.querySelector('#messageDraft').focus()");
      await send('Input.insertText', { text: 'Keep draft five after refresh' });
      await click('[aria-label="Move to toolbar"]');
      await evaluate('sessionNavigationFixture.preferences()');
      await waitFor(() => evaluate("Boolean(document.querySelector('.workspaceSettingsContent'))"), 'settings');
      await frame();
      await reload('/w/workspace/settings/preferences');
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-5') && document.querySelectorAll('[role=tab]').length === 2"), 'restored tabs');
      await evaluate("sessionNavigationFixture.hydrate('session-5')");
      assert.equal(await evaluate('sessionNavigationFixture.pathname()'), '/w/workspace/settings/preferences');
      assert.equal(await evaluate("document.querySelectorAll('.isChatFloating').length"), 1);
      assert.equal(await evaluate("document.querySelector('#messageDraft').value"), 'Keep draft five after refresh');
      assert.deepEqual(await evaluate('sessionNavigationFixture.mutations'), []);
      await click('.conversationTabItem:first-child [role=tab]');
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-4')"), 'first restored chat');
      await evaluate("sessionNavigationFixture.hydrate('session-4')");
      assert.equal(await evaluate("document.querySelector('#messageDraft').value"), 'Keep draft four after refresh');
      await click('[aria-label="Minimize chat"]'); await frame();
      await reload('/w/workspace/settings/preferences');
      await waitFor(() => evaluate("document.querySelectorAll('[role=tab]').length === 2"), 'minimized tabs restored');
      assert.equal(await evaluate("document.querySelectorAll('.isChatFloating').length"), 0);
      await click('.conversationTabItem:last-child [role=tab]');
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-5')"), 'reopened chat');
      await evaluate("sessionNavigationFixture.hydrate('session-5')");
      await click('.conversationTabItem:last-child .conversationTabClose'); await frame();
      await reload('/w/workspace/settings/preferences');
      await waitFor(() => evaluate("document.querySelectorAll('[role=tab]').length === 1"), 'closed tab remains closed');
      await reload('/w/workspace/sessions/session-4');
      await waitFor(() => evaluate("sessionNavigationFixture.connected('session-4')"), 'URL overrides saved selection');
      await evaluate("sessionNavigationFixture.hydrate('session-4')");
      assert.equal(await evaluate("document.querySelectorAll('.isChatFloating').length"), 0);
      assert.equal(await evaluate("document.querySelector('#messageDraft').value"), 'Keep draft four after refresh');
      assert.deepEqual(await evaluate('sessionNavigationFixture.mutations'), []);
      assert.deepEqual(await evaluate('sessionNavigationFixture.failures'), []);
    });
  } finally {
    await server.close(); const actual = await realpath(profile);
    assert.equal(dirname(actual), await realpath(tmpdir())); assert.ok(basename(actual).startsWith('centaeris-navigation-'));
    await rm(actual, { recursive: true, force: true });
  }
});
