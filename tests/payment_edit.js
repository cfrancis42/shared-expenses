// Isolated renderPayment regression. Does not contact Supabase or exercise a real browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);
let focused = null;
class FakeElement {
    constructor(tag) {
        this.tagName = tag.toUpperCase();
        this.children = [];
        this.handlers = {};
        this.open = false;
        this.textContent = '';
    }
    append(...children) { this.children.push(...children); }
    addEventListener(event, handler) { this.handlers[event] = handler; }
    focus() { focused = this; }
}
const byId = new Map(ids.map(id => [id, new FakeElement('div')]));
const doc = {
    getElementById: id => byId.get(id) || null,
    querySelectorAll: () => [],
    createElement: tag => new FakeElement(tag)
};
const calls = [];
const ctx = vm.createContext({
    document: doc,
    db: {auth: {getSession: async () => ({data: {session: null}})}},
    calls
});
(async () => {
    await vm.runInContext(fs.readFileSync(path.join(root, 'app.js'), 'utf8'), ctx);
    vm.runInContext(`
        profiles = [{id:'a',full_name:'A'},{id:'b',full_name:'B'}];
        openPayment = payment => calls.push(payment);
        function samplePayment(action='record', owner='a') {
            return {payment_id:'sample', action, entered_by:owner, payer:'b', recipient:'a',
                original_cents:'300', cents:'200', payment_date:'2026-01-02',
                events:[{action:'record',cents:'200',actor:'a',recorded_at:'2026-01-02T10:00:00Z'}]};
        }
        function renderAs(user, role, action, owner) {
            currentUser={id:user}; currentProfile={role};
            renderPayment(samplePayment(action,owner));
        }
    `, ctx);
    const list = byId.get('purchase-list');
    function render(user, role, action, owner) {
        vm.runInContext(`renderAs(${JSON.stringify(user)},${JSON.stringify(role)},${JSON.stringify(action)},${JSON.stringify(owner)})`, ctx);
        return list.children.at(-1);
    }
    function editor(card) { return card.children.find(n => n.className === 'payment-edit-actions'); }
    for (const [user, role, owner] of [['a','member','a'], ['b','admin','a']]) {
        const card = render(user, role, 'record', owner);
        assert.equal(card.className, 'purchase-card payment-card');
        const [header, date, direction] = card.children;
        assert.equal(header.className, 'purchase-header');
        assert.equal(header.children[0].className, 'purchase-description');
        assert.equal(header.children[0].textContent, 'Payment');
        assert.equal(header.children[1].className, 'purchase-amount');
        assert.equal(header.children[1].textContent, '$2.00');
        assert.equal(date.className, 'purchase-details');
        assert.equal(date.textContent, 'Jan 2, 2026 (UTC)');
        assert.equal(direction.className, 'purchase-details');
        assert.equal(direction.textContent, 'B → A');
        const menu = editor(card);
        assert.ok(menu);
        assert.equal(menu.tagName, 'DETAILS');
        assert.equal(menu.open, false);
        assert.equal(menu.children[0].tagName, 'SUMMARY');
        assert.equal(menu.children[0].textContent, 'Edit');
        assert.equal(menu.children[1].textContent, 'Correct Payment');
        assert.equal(menu.children[1].type, 'button');
        const audit = card.children.find(n => n.tagName === 'DETAILS' && n !== menu);
        assert.equal(audit.className, 'payment-audit');
        assert.equal(audit.children[0].textContent, 'Payment audit history');
        const prior = calls.length;
        menu.open = true;
        assert.equal(calls.length, prior, 'opening Edit must not invoke a payment action');
        menu.children[1].handlers.click();
        assert.equal(menu.open, false);
        assert.equal(focused, menu.children[0]);
        assert.equal(calls.length, prior + 1);
        assert.equal(calls.at(-1).payment_id, 'sample');
    }
    assert.equal(editor(render('b','member','record','a')), undefined);
    const reversed = render('a','admin','reverse','a');
    assert.equal(editor(reversed), undefined);
    assert.equal(reversed.children[0].children[0].textContent, 'Payment reversed');
    assert.equal(reversed.children[0].children[1].textContent, '$3.00');
    assert.equal(calls.length, 2);
    console.log('PASS: purchase-aligned payment header, original reversed amount, date and direction, compact default-closed Edit, existing audit, owner/admin access, nonowner/reversed denial, single correction delegation and focus restoration');
})().catch(error => {console.error(error); process.exitCode = 1;});
