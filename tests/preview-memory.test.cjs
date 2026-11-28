const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function browserFixture() {
  const observers = [], videos = [], listeners = {};
  const controls = new Map();
  const context = {
    document: {
      hidden: false,
      querySelectorAll: () => videos,
      addEventListener: (name, fn) => { listeners[name] = fn; },
    },
    window: {addEventListener() {}},
    IntersectionObserver: class {
      constructor(callback) { this.callback = callback; observers.push(this); }
      disconnect() {}
      observe() {}
    },
    $: id => {
      if (!controls.has(id)) controls.set(id, {addEventListener() {}});
      return controls.get(id);
    },
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../boti/static/library.js'), 'utf8'), context);
  const video = (paused = true) => ({
    paused, attrs: {src:'/api/clips/test/video'}, dataset:{previewSrc:'/api/clips/test/video'},
    loads:0,
    pause() { this.paused = true; },
    getAttribute(name) { return this.attrs[name] ?? null; },
    removeAttribute(name) { delete this.attrs[name]; },
    set src(value) { this.attrs.src = value; },
    load() { this.loads++; },
    closest(selector) { return selector === '.view' ? {hidden:false} : null; },
  });
  return {context, observers, videos, video};
}

test('offscreen paused previews release resources; playing video stays loaded', () => {
  const {observers,video} = browserFixture();
  const paused = video(true), playing = video(false);
  observers[0].callback([{target:paused,isIntersecting:false},{target:playing,isIntersecting:false}]);
  assert.equal(paused.getAttribute('src'),null);
  assert.equal(paused.loads,1);
  assert.notEqual(playing.getAttribute('src'),null);
});

test('hidden tabs release all preview sources and do not reload them', () => {
  const {context,observers,videos,video} = browserFixture();
  const current = video(false); videos.push(current); context.document.hidden = true;
  context.hydratePreviews();
  observers[0].callback([{target:current,isIntersecting:true}]);
  assert.equal(current.getAttribute('src'),null);
  assert.equal(current.paused,true);
});
