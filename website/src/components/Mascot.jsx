import { MASCOT } from '../brand';

// Baaz in a given pose (assets/web/mascot/baaz-<pose>.webp). title="" marks it decorative.
export default function Mascot({ pose = 'wave', className = '', title = `${MASCOT}, the baby falcon` }) {
  return <img src={`/mascot/${MASCOT.toLowerCase()}-${pose}.webp`} loading="lazy" decoding="async" alt={title} className={className} />;
}
