import React, {useState} from 'react';
import {createRoot} from 'react-dom/client';
import appearance from './appearance.json';
import './style.css';
function App(){
  const [name,setName]=useState('');
  const [greeting,setGreeting]=useState('');
  const [count,setCount]=useState(0);
  return <main><div className="eyebrow">SANDBOX BROWSER BENCHMARK</div>
    <h1 id="heading" style={{color:appearance.color}}>{appearance.heading}</h1>
    <p>Start an app, test it, edit the source, and see the change.</p>
    <form onSubmit={event=>{event.preventDefault();setGreeting(`Hello, ${name}!`)}}>
      <label htmlFor="name">Your name</label><input id="name" value={name} onChange={event=>setName(event.target.value)}/>
      <button id="greet" type="submit">Say hello</button>
    </form><p id="greeting" aria-live="polite">{greeting}</p>
    <button id="counter" onClick={()=>setCount(count+1)}>Clicks: {count}</button>
    <p className="note">The test changes the heading and its color in the source code.</p>
  </main>;
}
createRoot(document.getElementById('root')).render(<App/>);
