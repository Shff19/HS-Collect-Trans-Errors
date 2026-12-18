/* HS API Connect. Standalone builds receive this file from tools/sync_connect.py. */
;(function (root) {
  'use strict'
  const presets = {
    OpenAI: 'https://api.openai.com/v1', DeepSeek: 'https://api.deepseek.com/v1',
    Claude: 'https://api.anthropic.com/v1/messages',
    Gemini: 'https://generativelanguage.googleapis.com/v1beta/models',
    'Qwen · 百炼': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    'Doubao · 火山方舟': 'https://ark.cn-beijing.volces.com/api/v3',
    'GLM · 智谱': 'https://open.bigmodel.cn/api/paas/v4',
    Kimi: 'https://api.moonshot.cn/v1', SiliconFlow: 'https://api.siliconflow.cn/v1',
    OpenRouter: 'https://openrouter.ai/api/v1', Mistral: 'https://api.mistral.ai/v1',
    'Hunyuan · 腾讯混元': 'https://api.hunyuan.cloud.tencent.com/v1',
    Ollama: 'http://127.0.0.1:11434', 'LM Studio': 'http://127.0.0.1:1234/v1'
  }
  const protocols = {chat:'Chat Completions', responses:'Responses', anthropic:'Anthropic Messages',
    gemini:'Gemini', ollama:'Ollama', azure:'Azure OpenAI'}
  const local = host => ['localhost', '127.0.0.1', '[::1]'].includes(host)
  function routes(address, protocol = 'auto', model = '') {
    const raw = address.trim()
    if (!/^https?:\/\/[^/?#]+/i.test(raw) || raw.length > 4096 || /[\s\\\x00-\x1f\x7f]|#./.test(raw)) throw Error('Invalid API URL')
    const u = new URL(raw)
    const authority = raw.split('/')[2].split(/[?#]/)[0]
    if (authority.includes('@') || u.username || u.password || u.port === '0' ||
        (u.protocol !== 'https:' && !(local(u.hostname) && u.protocol === 'http:' && /^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/i.test(authority))) ||
        (u.search && !/^\?api-version=[\w.-]{1,80}$/i.test(u.search)) ||
        /^(?:169\.254\.|100\.100\.100\.200$|metadata(?:\.(?:google|azure)\.internal)?\.?$|\[fe[89ab])/i.test(u.hostname)) throw Error('HTTPS required · API Key → Key')
    u.hash = ''
    const path = u.pathname.replace(/\/+$/, '')
    const found = path.match(/\/(chat\/completions|responses|messages|models(?:\/[^/]+:generateContent)?|api\/(?:tags|chat|generate))$/i)
    const suffix = found?.[1].toLowerCase() || ''
    let base = found ? path.slice(0, found.index) : path
    if (protocol === 'auto') {
      if (suffix === 'responses') protocol = 'responses'
      else if (/\/deployments\//i.test(path) || u.hostname.endsWith('.openai.azure.com') || u.search) protocol = 'azure'
      else if (suffix === 'messages' || ((!suffix || suffix==='models') && u.hostname === 'api.anthropic.com')) protocol = 'anthropic'
      else if (suffix.startsWith('api/') || ((!path || path==='/api') && local(u.hostname) && u.port === '11434')) protocol = 'ollama'
      else if (suffix.startsWith('models/') || ((!suffix || suffix==='models') && u.hostname === 'generativelanguage.googleapis.com' && !path.includes('/openai'))) protocol = 'gemini'
      else protocol = 'chat'
    }
    if (!Object.hasOwn(protocols, protocol)) throw Error('Invalid protocol')
    if (!base && !found) base = ({gemini:'/v1beta', ollama:'', azure:'/openai/v1',
      responses:u.hostname.endsWith('.openai.azure.com') ? '/openai/v1' : '/v1'})[protocol] ?? '/v1'
    if (protocol === 'ollama') base = base.replace(/\/api$/, '')
    const id = protocol === 'gemini' ? model.replace(/^models\//, '') || (suffix.startsWith('models/') ? decodeURIComponent(found[1].slice(7).split(':')[0]) : '') : model
    if (['.', '..'].includes(id)) throw Error('Invalid model ID')
    const tail = {chat:'/chat/completions', responses:'/responses', anthropic:'/messages', azure:'/chat/completions',
      ollama:'/api/chat', gemini:`/models/${encodeURIComponent(id || '{model}')}:generateContent`}[protocol]
    if (!raw.endsWith('#')) u.pathname = base + tail
    const endpoint = u.href
    u.pathname = base.split('/deployments/')[0] + (protocol === 'ollama' ? '/api/tags' : '/models')
    return {protocol, endpoint, savedUrl:endpoint + (raw.endsWith('#') ? '#' : ''),
      catalog:u.href, local:local(u.hostname), host:u.hostname, model:id}
  }
  function parseCurl(text) {
    // Only extract literal fields. No shell, variable expansion or request execution.
    const urls = text.match(/https?:\/\/[^\s'"\\]+/gi) || []
    if (urls.length !== 1 || /[$`]/.test(urls[0])) throw Error('cURL · URL?')
    const url = urls[0]
    const key = text.match(/(?:authorization:\s*bearer\s+|(?:x-goog-api-key|x-api-key|api-key):\s*)([^'"\s\\]+)/i)?.[1] || ''
    const model = text.replace(/\\"/g,'"').match(/"model"\s*:\s*"([^"]+)"/)?.[1] || ''
    return {url, model:routes(url,'auto',model).model, key:/[$`%]/.test(key) ? '' : key}
  }
  const b64 = bytes => btoa(String.fromCharCode(...new Uint8Array(bytes)))
  const bytes = str => Uint8Array.from(atob(str), c => c.charCodeAt(0))
  async function profile(record, password, decrypt) {
    if (password.length < 10) throw Error('Password ≥ 10')
    const enc = new TextEncoder()
    const salt = decrypt ? bytes(record.salt) : crypto.getRandomValues(new Uint8Array(16))
    const iv = decrypt ? bytes(record.iv) : crypto.getRandomValues(new Uint8Array(12))
    const key = await crypto.subtle.importKey('raw', enc.encode(password), 'PBKDF2', false, ['deriveKey'])
    const aes = await crypto.subtle.deriveKey({name:'PBKDF2', salt, iterations:600000, hash:'SHA-256'}, key,
      {name:'AES-GCM',length:256}, false, ['encrypt','decrypt'])
    const params = {name:'AES-GCM', iv, additionalData:enc.encode('HS-Connect/1')}
    if (decrypt) return JSON.parse(new TextDecoder().decode(await crypto.subtle.decrypt(params, aes, bytes(record.data))))
    return {version:1, salt:b64(salt), iv:b64(iv), data:b64(await crypto.subtle.encrypt(params, aes, enc.encode(JSON.stringify(record))))}
  }
  function open(options) {
    const t = (zh, en) => options.en ? en : zh
    const host = document.createElement('div')
    const view = host.attachShadow({mode:'closed'})
    const el = (tag, parent, text = '', attrs = {}) => {
      const node = document.createElement(tag)
      node.textContent = text
      Object.assign(node, attrs)
      parent.append(node)
      return node
    }
    const css = `
      dialog{color-scheme:light dark;width:min(470px,calc(100vw - 52px));max-height:85vh;overflow:auto;padding:20px;
        border:1px solid #8886;border-radius:12px;background:Canvas;color:CanvasText;font:14px/1.5 system-ui,sans-serif}
      dialog::backdrop{background:#12192770}h2{margin:0;font-size:18px}section{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
      fieldset{border:0;padding:0;margin:0;min-width:0}label,summary,output{display:block;margin-top:12px}
      input,select,button,textarea{font:inherit;background:Canvas;color:CanvasText;border:1px solid #8888;border-radius:6px;padding:7px 10px}
      input,select,textarea{width:100%;box-sizing:border-box;margin-top:4px}button,summary{cursor:pointer}button:hover{border-color:#287acc}
      button:disabled{opacity:.6;cursor:wait}button.primary{background:#1761a2;color:white;border-color:transparent}
      small,output{overflow-wrap:anywhere;white-space:pre-line}small{display:block;opacity:.78;margin-top:6px}
      output{font-size:13px}output.error{color:light-dark(#b12e22,#ffb1a5)}section.end{justify-content:end;margin-top:15px}
      summary{display:list-item}button.close{border:none;font-size:19px;margin-left:auto;padding:0 7px}`
    if ('adoptedStyleSheets' in view && CSSStyleSheet.prototype.replaceSync) {
      const sheet = new CSSStyleSheet()
      sheet.replaceSync(css)
      view.adoptedStyleSheets = [sheet]
    } else el('style', view, css)
    const dialog = el('dialog',view)
    dialog.setAttribute('aria-label', t('添加模型连接','Add model connection'))
    const row = el('section',dialog)
    el('h2',row,t('添加模型连接','Add model connection'))
    const button = (parent, text, handler, className='') => el('button',parent,text,{type:'button',onclick:handler,className})
    const close = button(row, '×', () => dialog.close(), 'close')
    close.setAttribute('aria-label', t('关闭','Close'))
    const fields = el('fieldset',dialog)
    const control = (label, props={}, tag='input', parent=fields) => el(tag,el('label',parent,label),'',props)
    const preset = control(t('服务商','Provider'),{},'select')
    el('option',preset,t('快速添加 · 自定义','Quick add · Custom'),{value:''})
    for (const [name,address] of Object.entries(presets)) {
      const r = routes(address)
      if ((r.local && options.local === false) || (options.protocols && !options.protocols.includes(r.protocol)) ||
          (options.presetHosts && !options.presetHosts.includes(r.host))) continue
      el('option',preset,name,{value:address})
    }
    const url = control(t('API 地址','API URL'),{type:'url',placeholder:'https://…   /v1   /v1/chat/completions',autocomplete:'off'})
    const key = control('API Key',{type:'password',autocomplete:'new-password',maxLength:8192})
    const preview = el('small',fields)
    const commands = el('section',fields,'',{className:'end'})
    const advanced = el('details',fields)
    el('summary',advanced,t('高级设置 · cURL · 复用连接','Advanced · cURL · Reuse connection'))
    const protocol = control(t('协议','Protocol'),{},'select',advanced)
    el('option',protocol,t('自动识别','Auto'),{value:'auto'})
    for (const [value,name] of Object.entries(protocols)) {
      if (!options.protocols || options.protocols.includes(value)) el('option',protocol,name,{value})
    }
    const curl = control(t('粘贴 cURL（仅本地解析）','Paste cURL (parse locally)'),{rows:2},'textarea',advanced)
    const set = draft => {
      if (typeof draft.url !== 'string' || (draft.protocol && ![...protocol.options].some(o=>o.value===draft.protocol))) throw Error('Invalid protocol')
      routes(draft.url, draft.protocol, draft.model)
      preset.value = ''
      url.value = draft.url
      boundOrigin = draft.key ? origin() : ''
      manualModel = !!draft.model
      key.value = draft.key || ''
      protocol.value = draft.protocol || 'auto'
      reset()
      model.value = draft.model || ''
      show()
    }
    button(advanced,t('解析并填入','Import cURL'),() => {
      try { set(parseCurl(curl.value)); curl.value = '' } catch(e) { report(e.message,true) }
    })
    const model = control(t('模型 ID · 可直接输入','Model ID · manual entry supported'), {maxLength:256,placeholder:t('获取后选择，或手填','Select or type a model ID')})
    const list = el('datalist',fields,'',{id:'hs-models'})
    model.setAttribute('list', list.id)
    const choices = el('select',fields,'',{hidden:true})
    choices.setAttribute('aria-label',t('从目录选择模型','Select from catalog'))
    choices.onchange = () => {
      if (choices.value) {
        model.value = choices.value
        manualModel = false
        report('')
        show()
      }
    }
    const status = el('output',dialog)
    status.setAttribute('aria-live','polite')
    const report = (text,err=false) => {status.textContent=text; status.className=err?'error':''}
    const draft = () => {
      const id = model.value.trim()
      let r
      try { r = routes(url.value,protocol.value,id) }
      catch { throw Error(t('请核对地址：远程服务需 HTTPS，密钥请单独填写。','Use an HTTPS URL for remote services. Enter the API key separately.')) }
      if ((r.local && options.local === false) || (options.protocols && !options.protocols.includes(r.protocol))) throw Error(t('该工具不支持此地址或协议','Unsupported endpoint or protocol'))
      if (!options.storeProtocol && routes(r.savedUrl,'auto',r.model).protocol !== r.protocol) throw Error(t('该协议需要标准端点，请核对路径。','Use a standard endpoint for this protocol.'))
      if (options.exact === false && url.value.trim().endsWith('#')) throw Error(t('此工具需要标准地址，请移除末尾 #','Use a standard URL without a trailing #'))
      return {...r,url:url.value.trim(), key:key.value.trim(), name:`${preset.selectedIndex > 0 ? preset.selectedOptions[0].textContent : r.host} · ${r.model}` }
    }
    function show() {
      try {
        const d = draft()
        preview.textContent = `${protocols[d.protocol]} → ${d.endpoint.replace('%7Bmodel%7D','{model}')}`
        key.placeholder = d.local ? t('本机免密可留空','Optional on localhost') : 'API Key'
      } catch(e) { preview.textContent = url.value ? e.message : '' }
    }
    let manualModel = false
    let boundOrigin = ''
    function origin() { try { return new URL(url.value).origin } catch { return '' } }
    function reset() {
      list.replaceChildren()
      choices.replaceChildren()
      choices.hidden=true
      if (!manualModel) model.value=''
      report('')
      if (boundOrigin && origin() && origin() !== boundOrigin) {
        key.value=''
        boundOrigin=''
        report(t('目标服务已更换，请重新填写密钥。','Destination changed. Enter the new key.'))
      }
      show()
    }
    preset.onchange = () => {
      url.value = preset.value
      protocol.value = 'auto'
      reset()
      if (key.value && !boundOrigin) boundOrigin=origin()
    }
    url.oninput = () => { preset.value=''; reset() }
    url.onchange = () => { if (key.value && !boundOrigin) boundOrigin=origin() }
    key.oninput = () => {
      boundOrigin=key.value ? origin() : ''
      if (options.stageOnly) report('')
      else reset()
    }
    protocol.onchange = reset
    model.oninput = () => { manualModel=!!model.value; choices.value=model.value; report(''); show() }
    if (crypto.subtle) {
      el('small',advanced,t('要在其他工具中复用，请在保存前导出。文件含加密的地址、密钥、协议和模型 ID。',
        'To reuse this connection, export it before saving. The file encrypts the URL, key, protocol and model ID.'))
      const pass = control(t('加密连接文件口令 · 至少 10 位','Profile password · 10+ characters'),{type:'password',autocomplete:'new-password'},'input',advanced)
      const file = el('input',advanced,'',{type:'file',accept:'.hsapi',hidden:true})
      button(advanced,t('导入连接','Import profile'),()=>file.click())
      file.onchange = async () => {
        try {
          const f = file.files[0]
          if (!f || f.size > 65536) throw Error()
          const d = await profile(JSON.parse(await f.text()),pass.value,true)
          set(d); pass.value=''
          report(t('已导入，核对目标地址后测试。','Imported. Check the destination before testing.'))
        } catch { report(t('请检查口令和连接文件','Check the password and profile'),true) }
        file.value=''
      }
      button(advanced,t('导出加密连接','Export encrypted profile'),async () => {
        try {
          const {url,key,protocol,model} = draft()
          const encrypted = await profile({url,key,protocol,model},pass.value,false)
          const link = document.createElement('a')
          link.href = URL.createObjectURL(new Blob([JSON.stringify(encrypted)]))
          link.download = 'model.hsapi'
          link.click()
          setTimeout(()=>URL.revokeObjectURL(link.href),1000)
          pass.value=''
        } catch(e) { report(e.message,true) }
      })
    }
    el('small',dialog,options.note || t('测试仅发送模拟样例，可能产生少量费用。','Testing sends a sample and may incur a small charge.'))
    const end = el('section',dialog,'',{className:'end'})
    const run = async action => {
      fields.disabled = true
      for (const b of end.children) b.disabled=true
      const check = result => { if (result?.ok === false) throw Error(result.message || result.error); return result }
      try {
        const d = draft()
        if (d.key && boundOrigin && boundOrigin !== origin()) throw Error(t('目标服务已更换，请重新填写密钥。','Destination changed. Enter the new key.'))
        if (d.key) boundOrigin = origin()
        if (!d.key && !d.local && !(options.stageOnly && action==='models')) throw Error(t('请填写 API Key','Enter an API key'))
        if (d.key && !/^[\x21-\x7e]+$/.test(d.key)) throw Error(t('密钥不能含空格或非 ASCII 字符','Remove spaces or non-ASCII characters from the key'))
        if (action === 'models') {
          report(t('正在获取模型…','Loading models…'))
          const {models} = check(await options.request({...d,action}))
          if (!Array.isArray(models)) throw Error(t('目录格式无法识别','Invalid catalog response'))
          list.replaceChildren()
          choices.replaceChildren()
          choices.hidden = models.length < 2
          el('option',choices,t('从目录选择模型…','Select from catalog…'),{value:''})
          for (const id of models) {
            el('option',list,'',{value:id})
            if (!choices.hidden) el('option',choices,id,{value:id})
          }
          if (models.length === 1 && !manualModel) model.value = models[0]
          show()
          if (options.stageOnly) {
            report(models.length ? t(`本地目录可读 · ${models.length} 个模型，选定后填入表单`,`${models.length} local models · select one to fill the form`) :
              t('本地目录没有匹配的模型，请检查供应商','No matching local models. Check the provider.'))
          } else {
            report(models.length ? t(`目录可读 · ${models.length} 个模型，请选择后测试`,`${models.length} models · select and test`) : t('目录为空，请手动输入模型 ID','Empty catalog · enter a model ID'))
          }
          return
        }
        if (!d.model || d.model.length>256 || /[\s\x00-\x1f\x7f]/.test(d.model)) throw Error(t('请获取或输入模型 ID','Choose or enter a model ID'))
        if (options.stageOnly && action==='test') return
        const started = Date.now()
        if (action === 'test') {
          report(t('正在验证模型输出…','Checking model output…'))
          const result = check(await options.request({...d,action}))
          report(`${result.message || t('测试通过','Test passed')} · ${Date.now()-started} ms`)
        }
        if (!host.isConnected || !dialog.open) return
        check(await options.save(d))
        if (options.done) await options.done(d.model)
        dialog.close()
        if (!options.stageOnly) {
          const notice = el('div',document.body,action==='test'
            ? `${t('测试通过并已保存','Test passed and saved')} · ${Date.now()-started} ms`
            : t('已保存，尚未测试','Saved without testing'))
          notice.setAttribute('role','status')
          notice.style.cssText='position:fixed;z-index:2147483647;left:50%;bottom:25px;transform:translateX(-50%);padding:9px 15px;border-radius:7px;background:#183554;color:white;font:14px system-ui;pointer-events:none'
          setTimeout(()=>notice.remove(),3000)
        }
      } catch(e) {
        const hint = action === 'models' && !options.stageOnly ? t(' · 可手填模型 ID 继续测试',' · Enter a model ID to test directly') : ''
        const error = e.message || t('操作失败','Request failed')
        const secret = key.value.trim()
        report((secret ? error.split(secret).join('***') : error) + hint,true)
      } finally {
        fields.disabled=false
        for (const b of end.children) b.disabled=false
        if (action==='models') model.focus()
      }
    }
    button(commands,options.modelsLabel || t('获取模型','Get models'),()=>run('models'))
    button(end,options.saveLabel || t('仅保存','Save only'),()=>run('save'))
    if (!options.stageOnly) button(end,t('测试并保存','Test and save'),()=>run('test'),'primary')
    dialog.onclose = () => { host.remove(); view.replaceChildren() }
    if (options.initial) set(options.initial)
    document.body.append(host)
    dialog.showModal()
    url.focus()
  }
  root.HSConnect = {open, routes, parseCurl, profile, presets}
})(globalThis)
