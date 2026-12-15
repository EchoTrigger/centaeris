import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { createMessageScroll } from "../../src/chat/messageScroll.ts";

describe("message scrolling", () => {
  function fixture(reducedMotion = false) {
    const geometry = { height: 800, contentEnd: 1300, scrollTop: 500 };
    let following = true;
    let frame: ((time: number) => void) | undefined;
    const scroll = createMessageScroll({
      measure: () => geometry,
      scrollTo: value => { geometry.scrollTop = value; },
      requestFrame: callback => {
        assert.ok(!reducedMotion, "reduced motion must not schedule animation");
        frame = callback;
        return 1;
      },
      cancelFrame: () => { frame = undefined; },
      reducedMotion: () => reducedMotion,
      onFollowingChange: value => { following = value; },
    });
    return { geometry, scroll, following: () => following, tick(time: number) {
      const callback = frame;
      frame = undefined;
      callback?.(time);
    } };
  }

  it("moves only by the height of the new content and retargets during send", () => {
    const f = fixture();
    f.geometry.contentEnd += 100;
    f.scroll.followSend();
    f.tick(0); f.tick(160);
    assert.ok(f.geometry.scrollTop > 500 && f.geometry.scrollTop < 600);
    f.geometry.contentEnd += 50;
    f.scroll.update();
    f.tick(320);
    assert.equal(f.geometry.scrollTop, 650);
    f.geometry.contentEnd = 1600; f.scroll.update();
    assert.equal(f.geometry.scrollTop, 800);
    f.geometry.contentEnd = 1500; f.scroll.update();
    assert.equal(f.geometry.scrollTop, 700);
  });

  it("does not pull a short conversation up to reserve room for an answer", () => {
    const f = fixture();
    f.geometry.contentEnd = 500;
    f.geometry.scrollTop = 0;
    f.scroll.followSend();
    f.tick(0); f.tick(320);
    assert.equal(f.geometry.scrollTop, 0);
    f.geometry.height = 400;
    f.scroll.update();
    assert.equal(f.geometry.scrollTop, 100);
  });

  it("cancels send motion on manual reading and follows again at the natural bottom", () => {
    const f = fixture();
    f.geometry.contentEnd += 100;
    f.scroll.followSend(); f.tick(0); f.tick(80);
    f.scroll.pause();
    f.geometry.scrollTop = 400;
    f.tick(320);
    f.geometry.contentEnd = 1800; f.scroll.update();
    assert.equal(f.geometry.scrollTop, 400);
    assert.equal(f.following(), false);
    f.geometry.scrollTop = 800; f.scroll.userScroll();
    assert.equal(f.following(), false);
    f.geometry.scrollTop = 999.5; f.scroll.userScroll();
    assert.equal(f.following(), true);
    f.geometry.contentEnd = 2000; f.scroll.update();
    assert.equal(f.geometry.scrollTop, 1200);
  });

  it("returns to latest immediately with reduced motion or an explicit jump", () => {
    const f = fixture(true);
    f.geometry.contentEnd = 1400;
    f.scroll.followSend();
    assert.equal(f.geometry.scrollTop, 600);
    f.scroll.pause();
    f.geometry.scrollTop = 400;
    f.geometry.contentEnd = 1800; f.scroll.update();
    assert.equal(f.following(), false);
    assert.equal(f.geometry.scrollTop, 400);
    f.scroll.jump();
    assert.equal(f.following(), true);
    assert.equal(f.geometry.scrollTop, 1000);
  });

  it("does not resume following inside temporary reading space", () => {
    const f = fixture(true);
    f.scroll.pause();
    f.geometry.scrollTop = 700;
    f.scroll.userScroll();
    assert.equal(f.following(), false);
    f.geometry.contentEnd = 1800; f.scroll.update();
    assert.equal(f.geometry.scrollTop, 700);
  });

  it("cancels the previous send when switching conversations", () => {
    const f = fixture();
    f.geometry.contentEnd += 120;
    f.scroll.followSend(); f.tick(0); f.tick(80);
    f.scroll.reset();
    f.geometry.contentEnd = 1900; f.scroll.update();
    f.tick(160);
    assert.equal(f.geometry.scrollTop, 1100);
    assert.equal(f.following(), true);
    f.scroll.dispose();
  });
});
