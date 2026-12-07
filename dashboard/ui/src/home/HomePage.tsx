import { HomeActivity } from './HomeActivity';
import { HomeDevice } from './HomeDevice';
import type { Devices } from '../devices/useDevices';
import './home.css';

export function HomePage({ connection, onMirror }: { connection: Devices; onMirror: () => void }) {
  return <main className="home-page" aria-labelledby="workspace-title">
    <HomeDevice connection={connection} onMirror={onMirror}/>
    <HomeActivity key={JSON.stringify(connection.snapshot?.serial)} devices={connection.snapshot}/>
  </main>;
}
