// Isolated category presentation/validation and data request checks. This is
// not a substitute for tests/categories.sql and tests/ui.py.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '..');
const ids = [...fs.readFileSync(path.join(root, 'index.html'), 'utf8').matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);
class FakeElement {
    constructor(tag = 'div') { this.tagName = tag; this.children = []; this.handlers = {}; this._value = ''; }
    get value() { return this._value; }
    set value(value) { this._value = String(value); }
    appendChild(child) { this.children.push(child); }
    replaceChildren(...children) { this.children = children; }
    append(...children) { this.children.push(...children); }
    addEventListener(event, handler) { this.handlers[event] = handler; }
    querySelectorAll() { return []; }
    focus() {}
}
const elements = new Map(ids.map(id => [id, new FakeElement()]));
const calls = [];
let legacy = false;
const fixture = [
    { id: 1, name: 'Household', archived: false },
    { id: 2, name: 'Archived', archived: true }
];
const db = {
    auth: { getSession: async () => ({data: {session: null}}) },
    from(table) {
        assert.equal(table, 'categories');
        let columns = '';
        const query = {
            select(value) { columns = value; calls.push(['select', value]); return query; },
            order() { return query; }, range() { return query; },
            insert(value) { calls.push(['insert', value]); return query; },
            update(value) { calls.push(['update', value]); return query; },
            eq(key, value) { calls.push(['eq', key, value]); return query; },
            single: async () => ({data: fixture[0]}),
            then(resolve) {
                return Promise.resolve(legacy && columns.includes('archived')
                    ? {error: {code:'42703'}}
                    : {data: legacy ? fixture.map(({id,name}) => ({id,name})) : fixture}).then(resolve);
            }
        };
        return query;
    }
};
const context = vm.createContext({
    document: { getElementById: id => elements.get(id) || null,
        querySelectorAll: () => [], createElement: tag => new FakeElement(tag) },
    db, fixture
});
(async () => {
    await vm.runInContext(fs.readFileSync(path.join(root, 'app.js'), 'utf8'), context);
    await vm.runInContext('refreshCategories()', context);
    const select = elements.get('category');
    assert.deepEqual(select.children.map(n => n.value), ['', '1', '__add_category__']);
    assert.equal(elements.get('manage-categories').hidden, false);
    select.value = '1';
    assert.equal(vm.runInContext('selectedPurchaseCategory()', context), 1);
    select.value = '__add_category__';
    assert.throws(() => vm.runInContext('selectedPurchaseCategory()', context), /active category/);
    vm.runInContext("renderCategoryOptions('2')", context);
    assert.equal(select.children.find(n => n.value === '2').disabled, true);
    assert.throws(() => vm.runInContext('selectedPurchaseCategory()', context), /active category/);
    vm.runInContext("editingPurchase = {category_id:2}; renderCategoryOptions('2')", context);
    assert.equal(select.children.find(n => n.value === '2').disabled, false);
    assert.equal(vm.runInContext('selectedPurchaseCategory()', context), 2);
    assert.equal(vm.runInContext('categoryName(2)', context), 'Archived');
    vm.runInContext("editingPurchase = null; renderCategoryOptions('')", context);
    assert.equal(vm.runInContext('selectedPurchaseCategory()', context), null);
    assert.deepEqual(select.children.map(n => n.value), ['', '1', '__add_category__']);
    calls.length = 0;
    await vm.runInContext("writeCategory(fixture[0], {archived:true})", context);
    assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
        ['update', {archived:true}], ['eq','id',1], ['eq','name','Household'],
        ['eq','archived',false], ['select','id,name,archived']
    ]);
    calls.length = 0;
    await vm.runInContext("writeCategory(null, {name:'New'})", context);
    assert.deepEqual(JSON.parse(JSON.stringify(calls)), [['insert',{name:'New'}], ['select','id,name,archived']]);
    legacy = true;
    await vm.runInContext('refreshCategories()', context);
    assert.equal(elements.get('manage-categories').hidden, true);
    assert.deepEqual(select.children.map(n => n.value), ['', '1', '2']);
    assert.match(vm.runInContext("categoryError({code:'23505'})", context), /already exists/);
    assert.match(vm.runInContext("categoryError({code:'PGRST116'})", context), /another session/);
    console.log('PASS active/archived dropdown, existing archived edit, optional values, stable history labels, scoped conditional writes, legacy fallback and friendly errors');
})().catch(error => { console.error(error); process.exitCode = 1; });
