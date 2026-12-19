import { Component, type ReactNode } from 'react';
import { Button } from '@heroui/react';

/** One unexpected value in an answer (a field the panel reads without it being there) used to
 *  unmount everything: a blank window, which closing only hides beside the clock. The panel is
 *  replaced by this notice and a way back; the collection itself runs outside the window. */
export default class Recover extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    if (!this.state.failed) return this.props.children;
    return <main className="institutional-entry"><section className="panel" role="alert">
      <h1>O painel encontrou um erro</h1>
      <p>A coleta automática não depende desta janela e continua. Recarregue o painel para voltar a ver as tarefas.</p>
      <Button onPress={() => window.location.reload()}>Recarregar o painel</Button>
    </section></main>;
  }
}
