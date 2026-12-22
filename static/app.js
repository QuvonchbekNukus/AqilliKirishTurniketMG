'use strict';
for(const form of document.querySelectorAll('[data-photo-form]')){
 const file=form.querySelector('[data-photo]'), hidden=form.querySelector('[name=photo_data]');
 file.addEventListener('change',()=>{hidden.value='';file.setCustomValidity('');if(!file.files.length)return;const f=file.files[0];if(f.size>1048576||!['image/jpeg','image/png'].includes(f.type)){file.setCustomValidity('JPEG / PNG ≤ 1 MB');file.reportValidity();return}const reader=new FileReader();file.setCustomValidity('…');reader.onload=()=>{hidden.value=String(reader.result);file.setCustomValidity('')};reader.onerror=()=>{file.setCustomValidity('JPEG / PNG');file.reportValidity()};reader.readAsDataURL(f)});
}

// Refresh the pre-session immediately before a normal form submit. Never send credentials to this endpoint.
const loginForm=document.querySelector('[data-login-form]');
if(loginForm){
 const notice=document.querySelector('[data-login-notice]');const submitButton=loginForm.querySelector('button[type=submit],button');let sending=false,ready=false;
 function showMessage(text){notice.textContent=text;notice.hidden=false;notice.style.display='block';}
 async function refreshLoginToken(){
  let r=await fetch('/login/token',{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'}});let data=await r.json();
  if(data.status==='signed_in'){window.location.assign('/');return 'signed_in';}
  if(!r.ok || !['ok','renewed'].includes(data.status)){showMessage(loginForm.dataset.cookieMessage);return false;}
  if(data.status==='renewed'){
   r=await fetch('/login/token?verify=1',{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'}});data=await r.json();
   if(data.status==='signed_in'){window.location.assign('/');return 'signed_in';}
   if(!r.ok || !['ok','renewed'].includes(data.status)){showMessage(loginForm.dataset.cookieMessage);return false;}
  }
  if(typeof data.csrf!=='string'||!(/^[a-f0-9]{64}$/).test(data.csrf)){showMessage(loginForm.dataset.networkMessage);return false;}
  loginForm.querySelector('[name=csrf]').value=data.csrf;notice.hidden=true;notice.style.display='none';return true;
 }
 loginForm.addEventListener('submit',async e=>{
  if(ready)return;
  e.preventDefault();if(sending)return;sending=true;submitButton.disabled=true;
  try{const status=await refreshLoginToken();if(status===true){ready=true;submitButton.disabled=false;loginForm.requestSubmit();return;}}
  catch(_){showMessage(loginForm.dataset.networkMessage);}
  finally{sending=false;submitButton.disabled=false;}
 });
}
