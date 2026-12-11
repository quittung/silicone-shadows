const assert = require('node:assert/strict');
const {EditorSession} = require('../static/editor-session.js');
const session = new EditorSession({sizes:['Small','Medium','Large'], outlines:[
  {id:'', sizes:[], mode:'svg', original_id:'', state:{rating:'good', main_length:{start:[1,8],end:[1,2]}}},
]});
// Assigning the general outline to sizes keeps its vector basis and local edits.
session.outline('').paint = {local:true};
session.changeVariant({action:'add',id:'small',move_from:'',sizes:['Small']});
assert.equal(session.outline('small').original_id,'');
assert.deepEqual(session.outline('small').paint,{local:true});
assert.equal(session.collection().general,false);
session.changeVariant({action:'general'});
assert.equal(session.collection().general,true);
session.changeVariant({action:'add',id:'medium',sizes:['Medium']});
session.outline('medium').state.rating = 'unusable';
assert.throws(() => session.changeVariant({action:'assign',id:'small',sizes:['Medium']}), /already belongs/);
assert.deepEqual(session.outline('small').sizes,['Small']);
assert.throws(() => session.changeVariant({action:'add',id:'unknown',sizes:['Unknown']}), /Unknown size/);
session.changeVariant({action:'remove',id:''});
session.changeVariant({action:'remove',id:'small'});
assert.equal(session.outline('medium').state.rating,'unusable');
assert.throws(() => session.changeVariant({action:'remove',id:'medium'}), /at least one/);
// States are independent copies of the baseline; local operations never use fetch.
assert.equal(session.document.outlines[0].state.rating,'good');

// Missing steps cover every outline and use the active outline's uncaptured state.
const line = {start:[1,8], end:[1,2]};
const draft = new EditorSession({sizes:['Small','Medium'], outlines:[
  {id:'', sizes:[], mode:'photo', state:{rating:'good', main_length:line}},
  {id:'small', sizes:['Small'], mode:'photo', state:{}},
  {id:'medium', sizes:['Medium'], mode:'blank', state:{rating:'good'}},
]});
assert.deepEqual(draft.incompleteOutlines(), [
  {id:'small', missing:['length', 'rating']}, {id:'medium', missing:['image', 'length']},
]);
assert.deepEqual(draft.incompleteOutlines('small', {rating:'bad_perspective', main_length:line}).map(entry => entry.id), ['medium']);
// Unusable outlines need neither an image nor a length.
draft.outline('medium').state.rating = 'unusable';
draft.outline('small').state.rating = 'unusable';
assert.deepEqual(draft.incompleteOutlines(), []);

// Suggested photos: one outline per size group, unknown sizes skipped, a fallback for the rest.
const fresh = () => new EditorSession({sizes:['Small','Medium','Large'], outlines:[
  {id:'', sizes:[], mode:'photo', source:'catalog', state:{}},
]});
const picks = [{file:'pick-1.jpg', url:'/1'}, {file:'pick-2.jpg', url:'/2'}];
const photo = file => ({mode:'photo', source:'alternative', candidate:file, state:{rating:null}, strokes:[]});
const photos = new Map(['pick-1.jpg', 'pick-2.jpg', 'image-1.jpg'].map(file => [file, photo(file)]));
let ids = 0;
const newId = () => `v-${++ids}`;
const warnings = [];
const warn = console.warn;
console.warn = message => warnings.push(message);
try {
  let suggestion = fresh();
  assert.deepEqual(suggestion.suggestionPlan({picks}), {general:picks[0], variants:[]});
  suggestion.adoptSuggestion(suggestion.suggestionPlan({picks}), photos, newId);
  assert.equal(suggestion.outline('').candidate, 'pick-1.jpg');
  assert.equal(suggestion.outline('').source, 'alternative');

  suggestion = fresh();
  const outlines = [
    {sizes:['Small', 'Huge'], file:'pick-2.jpg'},
    {sizes:['Medium', 'Large', 'Small'], file:'image-1.jpg'},
  ];
  const plan = suggestion.suggestionPlan({picks, outlines});
  assert.equal(plan.general, null);
  assert.deepEqual(plan.variants.map(entry => entry.sizes), [['Small'], ['Medium', 'Large']]);
  assert.equal(warnings.length, 2);
  suggestion.adoptSuggestion(plan, photos, newId);
  assert.equal(suggestion.collection().general, false);
  assert.deepEqual(suggestion.outlines.map(entry => [entry.id, entry.sizes, entry.candidate]),
    [['v-1', ['Small'], 'pick-2.jpg'], ['v-2', ['Medium', 'Large'], 'image-1.jpg']]);
  // Shared files still give every outline its own editing state.
  assert.notEqual(suggestion.outline('v-1').state, photos.get('pick-2.jpg').state);

  suggestion = fresh();
  suggestion.adoptSuggestion(suggestion.suggestionPlan({picks, outlines:[{sizes:['Large'], file:'pick-2.jpg'}]}), photos, newId);
  assert.deepEqual(suggestion.outlines.map(entry => [entry.id, entry.candidate]), [['', 'pick-1.jpg'], ['v-3', 'pick-2.jpg']]);

  suggestion = fresh();
  const whole = suggestion.suggestionPlan({picks, outlines:[{sizes:['Small', 'Medium', 'Large'], file:'pick-2.jpg'}]});
  assert.equal(whole.general.file, 'pick-2.jpg');
  assert.deepEqual(whole.variants, []);
} finally { console.warn = warn; }
console.log('Editor session invariants passed.');
