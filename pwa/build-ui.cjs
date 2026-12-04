// Inline the shared design system and navigation into every page from one source.
const fs=require('node:fs');
const path=require('node:path');
const root=__dirname;
const version='2026.12.04.1';
const pages={'monitor.html':'monitor','bots.html':'bots','resources.html':'resources','login.html':'login'};
const css=fs.readFileSync(path.join(root,'ui/system.css'),'utf8').trim();
const js=fs.readFileSync(path.join(root,'ui/shell.js'),'utf8').trim();
const host=fs.readFileSync(path.join(root,'ui/host.js'),'utf8').trim();
const hostCSS=fs.readFileSync(path.join(root,'ui/host.css'),'utf8').trim();
// Shared files are served from /ui/ with a content hash, so browsers keep them until they change.
const crypto=require('node:crypto');
const asset=(name,text)=>`/ui/${name}?v=${crypto.createHash('sha256').update(text.replace(/\r\n/g,'\n')).digest('hex').slice(0,12)}`;
const urls={css:asset('system.css',css),hostCSS:asset('host.css',hostCSS),js:asset('shell.js',js),host:asset('host.js',host)};
const style=`<!-- FANXIN_UI_STYLE_START -->\n<link rel="stylesheet" href="${urls.css}" data-fanxin-ui="${version}">\n<!-- FANXIN_UI_STYLE_END -->`;
const script=`<!-- FANXIN_UI_SHELL_START -->\n<script src="${urls.js}" data-fanxin-shell></script>\n<!-- FANXIN_UI_SHELL_END -->`;
let changed=0;
for(const [file,page]of Object.entries(pages)){
  const target=path.join(root,file),before=fs.readFileSync(target,'utf8');let html=before;
  const wrapped=html.match(/<template id="fx-document" data-page="[^"]+">\r?\n<template data-fx-head>([\s\S]*?)<\/template>\r?\n<template data-fx-body>([\s\S]*?)<\/template>\r?\n<\/template>/);
  if(wrapped)html=`<!doctype html>\n<html lang="zh-CN"><head>${wrapped[1]}</head><body data-fx-page="${page}">${wrapped[2]}</body></html>\n`;
  html=html.replace(/<!-- FANXIN_UI_STYLE_START -->[\s\S]*?<!-- FANXIN_UI_STYLE_END -->\s*/g,'').replace(/<!-- FANXIN_UI_SHELL_START -->[\s\S]*?<!-- FANXIN_UI_SHELL_END -->\s*/g,'');
  html=html.replace(/<style id="fanxin-(?:workspace|navigation)-finish">[\s\S]*?<\/style>\s*/g,'');
  html=html.replace(/(<meta name="viewport"\s+content=")[^"]*(")/, '$1width=device-width,initial-scale=1,viewport-fit=cover,interactive-widget=resizes-content$2');
  html=html.replace(/<meta name="theme-color" content="[^"]*">/g,'<meta name="theme-color" content="#0a0a0a">');
  html=html.replace(/<meta name="fanxin-frontend-version" content="[^"]*">\s*/g,'');
  // Existing page hover rules also respect input capability; focus gets a shared visible outline.
  html=html.replace(/<style(\s[^>]*)?>([\s\S]*?)<\/style>/g,(_,attrs,body)=>{
    if((attrs||'').includes('data-fx-hover')||!body.includes(':hover'))return `<style${attrs||''}>${body}</style>`;
    return `<style${attrs||''} data-fx-hover>${body.replace(/([^{}]*:hover[^{}]*)\{([^{}]*)\}/g,(_,selector,declarations)=>`@media (hover:hover) and (pointer:fine){${selector}{${declarations}}}`)}</style>`;
  });
  const pageStyle=style;
  html=html.replace(/<link rel="icon"[^>]*>\s*/g,'');
  // The design system goes after a page's older styles (they were written against that order) and before the
  // block marked data-fx-page-style, so that block wins by order and needs no `html body[...]` selector prefix.
  const headEnd=html.indexOf('</head>'),firstStyle=html.slice(0,headEnd).search(/<style[^>]*\sdata-fx-page-style[\s>]/);
  if(firstStyle>=0)html=html.slice(0,firstStyle)+pageStyle+'\n'+html.slice(firstStyle);
  html=html.replace('</head>',`<link rel="icon" type="image/png" href="/icon-192.png">\n${firstStyle>=0?'':pageStyle+'\n'}<meta name="fanxin-frontend-version" content="${version}">\n</head>`);
  html=html.replace(/<body(?:\s[^>]*)?>/,`<body data-fx-page="${page}">`);
  const first=html.search(/<script(?:\s|>)/);if(first<0)throw Error('Missing page script: '+file);
  const pageScript=script;
  html=html.slice(0,first)+pageScript+'\n'+html.slice(first);
  if(page!=='login'){
    const head=html.match(/<head>([\s\S]*?)<\/head>/)[1],body=html.match(/<body\b[^>]*>([\s\S]*?)<\/body>/)[1];
    const title=head.match(/<title>([\s\S]*?)<\/title>/)?.[1]||'繁星';
    const installMetadata=(head.match(/<(?:link rel="(?:manifest|apple-touch-icon|icon)"|meta name="apple-mobile-web-app-(?:capable|title)")[^>]*>/g)||[]).join('');
    const hostStyle=`<link rel="stylesheet" href="${urls.css}" data-fx-host-style><link rel="stylesheet" href="${urls.hostCSS}" data-fx-host-style>`;
    const hostScript=`<script src="${urls.host}" data-fx-host></script>`;
    html=`<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,interactive-widget=resizes-content"><meta name="theme-color" content="#0a0a0a"><meta name="fanxin-frontend-version" content="${version}"><title>${title}</title>${installMetadata}${hostStyle}</head><body data-fx-page="shell">\n<template id="fx-document" data-page="${page}">\n<template data-fx-head>${head}</template>\n<template data-fx-body>${body}</template>\n</template>\n${hostScript}\n</body></html>\n`;
    if((html.match(/<template id="fx-document"/g)||[]).length!==1||(html.match(/<template data-fx-head>/g)||[]).length!==1||(html.match(/<template data-fx-body>/g)||[]).length!==1)throw Error('Nested application envelope: '+file);
  }
  if(process.argv.includes('--check')){if(html!==before){console.error('UI source out of date: '+file);process.exitCode=1;}}
  else if(html!==before){fs.writeFileSync(target,html);changed++;}
}
if(!process.argv.includes('--check'))console.log(`Shared UI generated for ${Object.keys(pages).length} pages; ${changed} updated.`);
