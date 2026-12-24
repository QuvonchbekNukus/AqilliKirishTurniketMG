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

const deviceModal=document.querySelector('#device-details-modal');
if(deviceModal){
 const nativeDialog=typeof deviceModal.showModal==='function';
 const passwordInput=deviceModal.querySelector('[data-device-password]');
 const emptyPassword=deviceModal.querySelector('[data-device-password-empty]');
 const togglePassword=deviceModal.querySelector('[data-toggle-device-password]');
 function clearPassword(){if(passwordInput){passwordInput.value='';passwordInput.type='password';}}
 function closeDeviceModal(){
  if(nativeDialog&&deviceModal.open)deviceModal.close();
  else{deviceModal.removeAttribute('open');clearPassword();}
 }

 document.querySelectorAll('[data-device-info]').forEach(button=>{
  button.addEventListener('click',async()=>{
   button.disabled=true;
   try{
    const response=await fetch('/equipment?info='+encodeURIComponent(button.dataset.deviceInfo),{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'}});
    if(!response.ok)throw new Error('device detail request failed');
    const data=await response.json();
    for(const element of deviceModal.querySelectorAll('[data-device-field]')){
     const key=element.dataset.deviceField;
     let value=data[key];
     if(key==='position'){
      value=value===1?deviceModal.dataset.positionEntry:value===-1?deviceModal.dataset.positionExit:deviceModal.dataset.positionOther;
     }
     element.textContent=value===null||value===undefined||value===''?'—':String(value);
    }
    if(passwordInput){
     passwordInput.value=data.password||'';
     passwordInput.type='password';
     emptyPassword.hidden=Boolean(data.password);
     togglePassword.hidden=!data.password;
    }
    if(nativeDialog)deviceModal.showModal();
    else{
     deviceModal.classList.add('device-modal-fallback');
     deviceModal.setAttribute('role','dialog');
     deviceModal.setAttribute('open','');
    }
   }catch(error){
    window.alert(button.dataset.loadError);
   }finally{
    button.disabled=false;
   }
  });
 });

 deviceModal.querySelector('[data-close-device-modal]').addEventListener('click',closeDeviceModal);
 deviceModal.addEventListener('close',clearPassword);
 deviceModal.addEventListener('click',event=>{
  if(event.target===deviceModal)closeDeviceModal();
 });
 if(!nativeDialog){
  document.addEventListener('keydown',event=>{
   if(event.key==='Escape'&&deviceModal.hasAttribute('open')){
    event.preventDefault();
    closeDeviceModal();
   }
  });
 }
 if(togglePassword){
  togglePassword.addEventListener('click',()=>{
   passwordInput.type=passwordInput.type==='password'?'text':'password';
  });
 }
}

document.querySelectorAll('[data-delete-device]').forEach(form=>{
 form.addEventListener('submit',event=>{
  if(!window.confirm(form.dataset.confirm))event.preventDefault();
 });
});
