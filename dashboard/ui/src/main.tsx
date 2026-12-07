import './workspace/style.css';
import { createRoot } from 'react-dom/client';
import { Workspace } from './workspace/Workspace';

createRoot(document.getElementById('root')!).render(<Workspace/>);
