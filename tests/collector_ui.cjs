// Run with node tests/collector_ui.cjs. No browser, Telegram or database required.
const assert=require('node:assert/strict');
const vm=require('node:vm');
const html=require('node:fs').readFileSync('miniapp/index.html','utf8');
const code=html.split('<script>').pop().split('</script>')[0];
async function run(role){
    const members=[{id:1,name:'Иван'},{id:2,name:'<Пётр>'}];
    const user={members,user:members[0],stats:{},daily_norm:20,date:'2026-12-24',photo_urls:{},legend:[],
                is_admin:role==='admin',is_collector:role==='collector'};
    const ledger={active:true,collectors:[2],debts:[1,2,3].map(id=>({
        id,report_date:'2026-12-2'+id,telegram_user_id:id===1?1:2,
        members:{display_name:members[id===1?0:1].name},daily_norm:20,actual_count:14
    }))};
    const app={},nav={},calls=[],store=new Map();
    const context=vm.createContext({
        crypto:require('node:crypto').webcrypto,confirm:()=>true,window:{scrollTo(){}},
        localStorage:{getItem(){},setItem(){}},
        sessionStorage:{getItem:k=>store.get(k),setItem:(k,v)=>store.set(k,v),removeItem:k=>store.delete(k)},
        document:{body:{classList:{remove(){},contains(){return false}}},querySelector:s=>s==='#nav'?nav:app,querySelectorAll:()=>[]},
        fetch:async(url,opt)=>{
            if(opt.body)calls.push(JSON.parse(opt.body));
            return {ok:true,json:async()=>url==='/api/miniapp'?user:url==='/api/debts'?ledger:{doctors:[],leaves:[]}};
        }
    });
    const evaluate=src=>vm.runInContext(src,context);
    const tick=()=>new Promise(resolve=>setImmediate(resolve));
    evaluate(code);await tick();
    assert.match(nav.innerHTML,/Больняки/);
    assert.equal(nav.innerHTML.includes('Должники'),role!=='user');
    assert.equal(nav.innerHTML.includes('Настройки'),role==='admin');
    evaluate('switchTab(2)');await tick();
    assert.match(app.innerHTML,/Больняки/);
    if(role==='user')return;
    evaluate('switchTab(3)');await tick();
    assert.equal(app.innerHTML.match(/<section/g).length,2);
    assert.equal(app.innerHTML.match(/>Прощён/g).length,role==='admin'?3:2);
    assert.match(app.innerHTML,/&lt;Пётр&gt;/);
    for(const action of ['paid','reminded','mistake']){
        evaluate("resolveDebt(2,'"+action+"')");await tick();
        assert.equal(calls.at(-1).action,action);
        assert.ok(calls.at(-1).request_id);
    }
    if(role==='admin'){
        evaluate('switchTab(4)');await tick();
        assert.match(app.innerHTML,/Коллекторы/);
        for(const on of [true,false]){
            evaluate('setCollector(2,'+on+')');await tick();
            assert.deepEqual(calls.at(-1),{user_id:2,appoint:on});
        }
    }
}
Promise.all(['admin','collector','user'].map(run)).then(()=>console.log('3 roles OK'));
