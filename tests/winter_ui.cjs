const assert=require('node:assert/strict');
const vm=require('node:vm');
const html=require('node:fs').readFileSync('miniapp/index.html','utf8');
const code=html.split('<script id="winter-theme">')[1].split('</script>')[0];
let time,timeout;
const hooks={},classes=new Set(),nodes=new Map();
const body={
    append(...items){for(const node of items){assert(!nodes.has(node.id));nodes.set(node.id,node)}},
    classList:{contains:c=>classes.has(c),toggle:(c,on)=>on?classes.add(c):classes.delete(c)}
};
const document={
    hidden:false,body,addEventListener:(k,fn)=>hooks[k]=fn,getElementById:id=>nodes.get(id),
    createElement:()=>({style:{},children:[],append(x){this.children.push(x)},
        setAttribute(k,v){this[k]=v},remove(){nodes.delete(this.id)}})
};
const context=vm.createContext({
    document,window:{addEventListener:document.addEventListener},
    Date:class extends Date{constructor(){super(time)}},
    clearTimeout(){timeout=null},setTimeout(fn,delay){timeout={fn,delay};return 1}
});
function verify(on){
    assert.equal(classes.has('winter'),on);
    assert.equal(nodes.size,on?2:0);
    if(on){
        assert.equal(nodes.get('winter-lights').children.length,21);
        assert.equal(nodes.get('winter-snow').children.length,26);
        for(const node of nodes.values())assert.equal(node['aria-hidden'],'true');
    }
}
time=Date.parse('2026-12-09T20:59:59.900Z');
vm.runInContext(code,context);verify(false);
assert.equal(timeout.delay,150);
time+=timeout.delay;timeout.fn();verify(true);
for(const [stamp,active] of [
    ['2026-12-24T18:00Z',true],['2026-12-31T21:00Z',true],
    ['2027-01-14T20:59:59Z',true],['2027-01-14T21:00Z',false],
    ['2027-07-14T00:00Z',false],['2027-12-09T21:00Z',true]
]){
    time=Date.parse(stamp);hooks.pageshow();verify(active);
}
document.hidden=true;hooks.visibilitychange();
assert(classes.has('winter-paused'));assert.equal(timeout,null);
time=Date.parse('2028-01-14T21:00Z');
document.hidden=false;hooks.visibilitychange();verify(false);
assert(!classes.has('winter-paused'));
console.log('Winter date boundaries, recurrence, suspend/resume and layers OK');
