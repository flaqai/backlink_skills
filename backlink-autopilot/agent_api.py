"""任务层只调用本文件。替换传输方式时只需注册相同接口的适配器。"""
import agent_orca
drivers={'orca':agent_orca}

def driver(s):
    if s.get('driver') not in drivers:
        raise RuntimeError('未找到批次原接口，请核查原版本和会话，不自动改派。')
    return drivers[s['driver']]

def choose(title,items,optional=False):
    if not items:raise RuntimeError('没有可选的'+title+'，请检查本机安装和模型配置。')
    for i,(key,label) in enumerate(items.items(),1):print(i,label if label==key else f'{label} [{key}]')
    while True:
        k=input(title+'，输入编号或标识'+('，回车沿用' if optional else '')+'：').strip()
        if optional and not k:return None
        if k in items:return k
        if k.isdecimal() and 0<int(k)<=len(items):return list(items)[int(k)-1]
        print('请从上方列表选择。')

def select_driver():
    return next(iter(drivers)) if len(drivers)==1 else choose('运行接口',{k:k for k in drivers})

def select_routes(catalog):
    def pick(role,optional=False):
        agent=choose(role+'平台',{k:k for k in catalog},optional)
        if not agent:return None
        models=catalog[agent]
        model=choose(role+'模型',{k:m['label'] for k,m in models.items()})
        levels=models[model]['levels']
        effort=choose('推理强度（回车使用平台设置）',{k:k for k in levels},True) if levels else None
        return dict(agent=agent,model=model,effort=effort)
    master=pick('主控')
    worker=pick('品牌执行器（回车沿用主控全部设置）',True)
    return dict(master=master,worker=worker or master.copy())

def route(s,who):
    return s['routes']['master' if who=='master' else 'worker']

def validate(routes,catalog):
    for r in routes.values():
        m=catalog.get(r['agent'],{}).get(r['model'])
        if not m or (r['effort'] and r['effort'] not in m['levels']):
            raise RuntimeError('原平台、模型或推理强度当前不可用，未切换或重派。')

def state(s,who):
    return driver(s).state(s['tree'],route(s,who),s['ids'][who])

def deliver(s,who,text):
    d=driver(s)
    if who in s['ids']:
        sid=s['ids'][who]
        d.message(sid,text,False)
    else:
        sid=d.launch(s['tree'],route(s,who),text,who=='master')
    if not isinstance(sid,str) or not sid:raise RuntimeError('未取得会话标识')
    return sid

def interrupt(s,who,text):
    driver(s).message(s['ids'][who],text,True)
