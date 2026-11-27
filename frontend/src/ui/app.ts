import type {
  FrontendMessage,
  SubsystemStatus,
  WorkflowCommand,
  WorkflowStateType,
  ObjectInfo,
} from '../contracts.js';
import { FrontendClient } from '../api/client.js';
import { createInitialState, reduceState, type UiState } from '../state/store.js';
import { StateMachineModal } from './state-machine-modal.js';
import type { ModalData, ModalKind } from './state-machine-modal.js';
import { ConfigWizard } from './config-wizard.js';
import { buildStateStyles, getTotalSteps } from '../config/object-styles.js';
import { deriveButtonRules } from '../config/operator-buttons.js';
import { getStateMessage } from '../config/state-messages.js';

interface AppConfig {
  wsUrl?: string;
  onStateChange?: (state: WorkflowStateType) => void;
}

/** Create an element with an optional class and text content (DOM-safe). */
function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/**
 * Semantic tone class for a subsystem card.
 *
 * The backend computes the tone from the configured vocabulary
 * (global.yaml `states:` -- which states are ready / non-work / error), so
 * the UI renders it as-is instead of enumerating state names (F3). A
 * missing info means the subsystem has not reported yet: offline.
 */
function subsystemTone(info: SubsystemStatus | undefined): string {
  if (!info) return 'offline';
  return info.tone || 'busy';
}

/**
 * The workflow's error state, from the broadcast definition
 * (workflow.yaml metadata.error_state) -- the state that shows the concrete
 * error detail in the workflow message (F5).
 */
function workflowErrorState(s: UiState): string | null {
  const meta = s.workflowStateMachine?.metadata;
  const err = meta?.error_state;
  return typeof err === 'string' && err ? err : null;
}

export class App {
  private client: FrontendClient;
  private state = createInitialState();
  private onStateChange?: (state: WorkflowStateType) => void;
  private detailModal: StateMachineModal;
  private detailRef: { kind: ModalKind; id: string } | null = null;
  private configWizard: ConfigWizard;

  constructor(config: AppConfig = {}) {
    this.client = new FrontendClient(config.wsUrl || 'ws://localhost:8080');
    this.onStateChange = config.onStateChange;
    this.detailModal = new StateMachineModal();
    // Configuration wizard: debug mode only. It owns its own DOM/state and
    // receives the backend's config_* messages directly (below).
    this.configWizard = new ConfigWizard(document.body, (command, data) =>
      this.client.send(command, data),
    );
  }

  start(): void {
    this.client.connect((msg) => this.onMessage(msg));
    this.render();
    // Stop/start recovery (R14): the *Keep object scenario* switch.
    const scenarioToggle = document.getElementById(
      'scenarioMemoryToggle',
    ) as HTMLInputElement | null;
    scenarioToggle?.addEventListener('change', () => {
      this.setScenarioMemory(scenarioToggle.checked);
    });
  }

  stop(): void {
    this.client.close();
  }

  private onMessage(msg: FrontendMessage): void {
    // Connection status (pseudo-events pushed by the client on open/close)
    if (this.client.connected) {
      if (this.state.connectionStatus !== 'connected') {
        this.state = { ...this.state, connectionStatus: 'connected' };
      }
    } else {
      this.state = { ...this.state, connectionStatus: 'disconnected' };
    }

    this.state = reduceState(this.state, msg);
    this.render();
    // The wizard handles the config_* events itself so its unsaved buffers
    // survive the live status broadcasts that re-render the rest of the UI.
    this.configWizard.onBackendMessage(msg);

    if (this.onStateChange) {
      this.onStateChange(this.state.workflowState);
    }
  }

  sendCommand(cmd: WorkflowCommand): void {
    this.client.send(cmd);
  }

  /**
   * Stop/start recovery (R14): enable/disable *Keep object scenario*.
   * The state is updated optimistically (the next status broadcast
   * echoes the backend's persisted choice).
   */
  setScenarioMemory(enabled: boolean): void {
    this.client.send('set_scenario_memory' as WorkflowCommand, { enabled });
    this.state = { ...this.state, scenarioMemory: enabled };
    this.render();
  }

  /**
   * Open the configuration wizard (debug mode only).
   * It is gated on the debug flag broadcast by the backend (--debug), the
   * same flag that reveals its top-bar button.
   */
  openConfigWizard(): void {
    if (!this.state.debug?.enabled) return;
    this.configWizard.open();
  }

  /** Assign (or replace) the operator alias ID of an object. */
  assignAlias(objectId: string, alias: string): void {
    this.client.send('assign_alias', { object_id: objectId, alias });
  }

  /**
   * Validate an alias against the backend's constraint (global.yaml
   * alias_pattern, broadcast in the display config -- F7).
   * @returns an error message, or null when the alias is valid.
   */
  validateAlias(alias: string): string | null {
    try {
      if (new RegExp(this.state.aliasPattern).test(alias)) return null;
    } catch {
      // Malformed pattern from config: fall back to a non-empty check.
      return alias.trim() ? null : 'Alias must not be empty';
    }
    return `Invalid alias: must match ${this.state.aliasPattern}`;
  }

  /**
   * Simulation mode (--simulation): toggle whether one subsystem is served
   * by its simulated process or by the real hardware. The backend rejects
   * it when it is not running with --simulation, or when the workflow is
   * not in a pre-start state (idle / stopped / error).
   */
  toggleSubsystemSimulation(subsystemId: string): void {
    this.client.send('toggle_subsystem_simulation', { subsystem: subsystemId });
  }

  /**
   * Debug mode (--debug): inject an MQTT message on one of the topics a
   * real subsystem is expected to publish, as if the subsystem sent it.
   * The backend rejects it when it is not running with --debug.
   */
  sendDebugSubsystemMessage(
    subsystemId: string,
    topic: string,
    payload: Record<string, unknown>,
  ): void {
    this.client.send('debug_send_subsystem_message', {
      subsystem: subsystemId,
      topic,
      payload,
    });
  }

  // UI rendering
  private render(): void {
    this.updateWizardButton();
    this.updateStateBadge();
    this.updateWorkflowMessage();
    this.updateProgress();
    this.updateObjectsGrid();
    this.updateAliasSelect();
    this.updateAliasInputConstraint();
    this.updateSubsystemGrid();
    this.updateSimulationBadge();
    this.updateActionButtons();
    this.updateConnectionIndicator();
    this.updateScenarioSwitch();
    this.updateEventLog();
    // Keep the state machine inspector live while it is open
    if (this.detailRef) {
      this.detailModal.update(this.buildDetailData(this.detailRef.kind, this.detailRef.id));
    }
  }

  // ------------------------------------------------------------------
  // State machine inspector (subsystem / object detail modal)
  // ------------------------------------------------------------------
  openDetail(kind: ModalKind, id: string): void {
    this.detailRef = { kind, id };
    this.detailModal.open(
      this.buildDetailData(kind, id),
      () => {
        this.detailRef = null;
      },
      (topic, payload) => {
        // Only reachable from subsystem modals (the debug panel is hidden
        // for object modals and when debug mode is off).
        if (this.detailRef && this.detailRef.kind === 'subsystem') {
          this.sendDebugSubsystemMessage(this.detailRef.id, topic, payload);
        }
      },
    );
  }

  private buildDetailData(kind: ModalKind, id: string): ModalData {
    if (kind === 'subsystem') {
      const info = this.state.subsystems[id];
      const cfg = this.state.subsystemsConfig.find((c) => c.name === id);
      const def = this.state.subsystemStateMachines[id] || null;
      const rawState = info?.state || null;
      const currentState = rawState && def && def.states[rawState] ? rawState : null;
      return {
        kind,
        id,
        title: cfg?.display_name || id,
        subtitle: `subsystem · ${id}${cfg?.type ? ` · ${cfg.type}` : ''}`,
        def,
        currentState,
        stateDescription:
          (currentState && def?.states[currentState]?.description) ||
          (info?.state_description || ''),
        subsystemMessages: this.state.subsystemMessages[id] || [],
        // Debug mode (--debug): offer the manual MQTT injection panel with
        // the topics the real subsystem is expected to publish.
        debugTopics: this.state.debug?.enabled
          ? this.state.debug.topics[id] || undefined
          : undefined,
        // Ready state from the configured vocabulary (F5): the debug panel's
        // state quick-pick mirrors the ready flag in the status payload.
        readyState: this.state.readyState,
      };
    }
    const obj = this.state.objects.find((o) => o.object_id === id);
    const def = this.state.objectStateMachine;
    const rawState = obj?.state || null;
    const currentState = rawState && def && def.states[rawState] ? rawState : null;
    return {
      kind,
      id,
      title: id,
      subtitle: `object · ${rawState || 'unknown state'}`,
      def,
      currentState,
      stateDescription:
        obj?.state_description || (currentState && def?.states[currentState]?.description) || '',
      objectMessages: this.state.objectMessages[id] || [],
      // Measurement points received for this object (R12), rendered in
      // the object window as soon as the backend stores them.
      objectPoints: obj?.points || [],
    };
  }

  // ------------------------------------------------------------------
  // Panel updates
  // ------------------------------------------------------------------

  /** Show the wizard button only when the backend runs with --debug. */
  private updateWizardButton(): void {
    const btn = document.getElementById('btnConfigWizard') as HTMLButtonElement | null;
    if (!btn) return;
    const enabled = Boolean(this.state.debug?.enabled);
    btn.hidden = !enabled;
    btn.disabled = !enabled;
  }

  private updateStateBadge(): void {
    const badge = document.getElementById('stateBadge');
    if (!badge) return;
    badge.textContent = this.state.workflowState;
    badge.className = `state-badge ${this.state.workflowState}`;
  }

  private updateWorkflowMessage(): void {
    const elMsg = document.getElementById('workflowMessage');
    if (!elMsg) return;
    // Error state (workflow.yaml metadata.error_state): always show the
    // concrete error detail; otherwise the message from global.yaml
    // (workflow_states, sent in the display config).
    const errorState = workflowErrorState(this.state);
    elMsg.textContent = getStateMessage(
      this.state.workflowState,
      this.state.workflowStateMessages,
      errorState !== null && this.state.workflowState === errorState,
      this.state.error,
    );
  }

  private updateProgress(): void {
    const label = document.getElementById('progressLabel');
    const fill = document.getElementById('progressFill');
    const pct = document.getElementById('progressPct');
    const { progress, totalObjects } = this.state;
    const percent =
      totalObjects > 0 ? Math.min(Math.round((progress / totalObjects) * 100), 100) : 0;
    if (label) label.textContent = `Progress: ${progress} / ${totalObjects}`;
    if (fill) fill.style.width = `${percent}%`;
    if (pct) pct.textContent = `${percent}%`;
  }

  private updateObjectsGrid(): void {
    const grid = document.getElementById('objectsGrid');
    if (!grid) return;

    const countEl = document.getElementById('objectsCount');
    if (countEl) {
      const n = this.state.objects.length;
      countEl.textContent = `${n} object${n === 1 ? '' : 's'}`;
    }

    const objects = this.state.objects;
    if (objects.length === 0) {
      grid.innerHTML = '';
      grid.appendChild(el('div', 'empty-hint', 'No objects tracked yet'));
      return;
    }

    // Build state styles from backend config when available, else defaults
    const stateOrder =
      this.state.objectStateOrder.length > 0 ? this.state.objectStateOrder : undefined;
    const stateColors =
      Object.keys(this.state.objectStateColors).length > 0
        ? this.state.objectStateColors
        : undefined;
    const stateStyles = buildStateStyles(stateOrder, stateColors);
    const totalSteps = getTotalSteps(stateOrder);
    const finalStates = this.state.objectFinalStates;

    // Track existing cards by object_id for incremental updates
    const existingCards = new Map<string, HTMLElement>();
    for (const child of grid.children) {
      if (child instanceof HTMLElement && child.dataset.objectId) {
        existingCards.set(child.dataset.objectId, child);
      }
    }

    const newCardElements: HTMLElement[] = [];
    const seenObjectIds = new Set<string>();

    for (const obj of this.state.objects) {
      const objectId = obj.object_id;
      seenObjectIds.add(objectId);

      const style = stateStyles[obj.state] || { colorClass: 'gray', stepIndex: 0 };
      const stepIndex = style.stepIndex;
      const percent =
        totalSteps > 0 ? Math.round(((stepIndex + 1) / totalSteps) * 100) : 0;
      const done =
        finalStates.length > 0
          ? finalStates.includes(obj.state)
          : style.colorClass === 'analyzed';

      let card = existingCards.get(objectId);
      if (card) {
        // Update existing card in place
        this.updateObjectCard(card, obj, style, stepIndex, percent, done, finalStates, totalSteps);
        existingCards.delete(objectId);
      } else {
        // Create new card
        card = this.createObjectCard(obj, style, stepIndex, percent, done, finalStates, totalSteps);
      }
      newCardElements.push(card);
    }

    // Remove cards for objects that no longer exist
    for (const [, oldCard] of existingCards) {
      oldCard.remove();
    }

    // Reorder cards only when the order actually differs: appendChild
    // MOVES nodes (remove + insert), which forces a reflow and visibly
    // flickers the images every status broadcast.
    let orderChanged = newCardElements.length !== grid.children.length;
    if (!orderChanged) {
      for (let i = 0; i < newCardElements.length; i++) {
        if (grid.children[i] !== newCardElements[i]) {
          orderChanged = true;
          break;
        }
      }
    }
    if (orderChanged) {
      for (const card of newCardElements) {
        grid.appendChild(card); // moves existing nodes into position
      }
    }

    // Clean up empty-hint if present
    const emptyHint = grid.querySelector('.empty-hint');
    if (emptyHint) emptyHint.remove();
  }

  private createObjectCard(
    obj: ObjectInfo,
    style: { colorClass: string; stepIndex: number },
    stepIndex: number,
    percent: number,
    done: boolean,
    finalStates: string[],
    totalSteps: number
  ): HTMLElement {
    const card = el('div', 'object-card');
    card.dataset.objectId = obj.object_id;
    if (done) card.classList.add('is-done');
    card.title = 'Click to view state machine and internal messages';

    const top = el('div', 'object-top');
    top.appendChild(el('span', 'object-name', obj.object_id));
    const chip = el('span', `object-state state-${style.colorClass}`, obj.state);
    chip.title = obj.state;
    top.appendChild(chip);

    const foot = el('div', 'object-foot');
    const bar = el('div', 'object-bar');
    const barFill = el('div', 'object-bar-fill');
    barFill.style.width = `${percent}%`;
    bar.appendChild(barFill);
    foot.appendChild(bar);
    foot.appendChild(el('span', 'object-step', `${stepIndex + 1}/${totalSteps}`));

    card.appendChild(top);
    if (obj.alias) {
      const aliasEl = el('div', 'object-alias', obj.alias);
      aliasEl.title = 'Alias ID (local database)';
      card.appendChild(aliasEl);
    }
    if (obj.vision_image_url) {
      const img = document.createElement('img');
      img.src = obj.vision_image_url;
      img.alt = `Vision capture for ${obj.object_id}`;
      img.className = 'object-vision-image';
      img.title = 'Vision system capture';
      img.loading = 'lazy';
      img.onerror = () => {
        img.style.display = 'none';
        console.warn(`Vision image not found: ${img.src}`);
      };
      card.appendChild(img);
    }
    card.appendChild(el('div', 'object-state-desc', obj.state_description || ''));

    const foot2 = el('div', 'object-foot');
    const bar2 = el('div', 'object-bar');
    const barFill2 = el('div', 'object-bar-fill');
    barFill2.style.width = `${percent}%`;
    bar2.appendChild(barFill2);
    foot2.appendChild(bar2);
    foot2.appendChild(el('span', 'object-step', `${stepIndex + 1}/${totalSteps}`));
    card.appendChild(foot2);

    card.addEventListener('click', () => this.openDetail('object', obj.object_id));
    return card;
  }

  private updateObjectCard(
    card: HTMLElement,
    obj: ObjectInfo,
    style: { colorClass: string; stepIndex: number },
    stepIndex: number,
    percent: number,
    done: boolean,
    finalStates: string[],
    totalSteps: number
  ): void {
    card.dataset.objectId = obj.object_id;
    card.classList.toggle('is-done', done);
    card.title = 'Click to view state machine and internal messages';

    const nameEl = card.querySelector('.object-name');
    if (nameEl) nameEl.textContent = obj.object_id;

    const chip = card.querySelector('.object-state') as HTMLElement | null;
    if (chip) {
      chip.textContent = obj.state;
      chip.className = `object-state state-${style.colorClass}`;
      chip.title = obj.state;
    }

    const barFill = card.querySelector('.object-bar-fill') as HTMLElement | null;
    if (barFill) barFill.style.width = `${percent}%`;

    const stepEl = card.querySelector('.object-step') as HTMLElement | null;
    if (stepEl) stepEl.textContent = `${stepIndex + 1}/${totalSteps}`;

    const descEl = card.querySelector('.object-state-desc');
    if (descEl) descEl.textContent = obj.state_description || '';

    // Update alias
    let aliasEl = card.querySelector('.object-alias') as HTMLElement | null;
    if (obj.alias) {
      if (!aliasEl) {
        aliasEl = el('div', 'object-alias', obj.alias);
        aliasEl.title = 'Alias ID (local database)';
        const descEl = card.querySelector('.object-state-desc') as HTMLElement | null;
        if (descEl) descEl.parentNode!.insertBefore(aliasEl, descEl);
      } else {
        aliasEl!.textContent = obj.alias;
      }
    } else if (aliasEl) {
      aliasEl.remove();
    }

    // Update vision image
    let imgEl = card.querySelector('.object-vision-image') as HTMLImageElement | null;
    if (obj.vision_image_url) {
      if (!imgEl) {
        const newImg = document.createElement('img');
        newImg.className = 'object-vision-image';
        newImg.alt = `Vision capture for ${obj.object_id}`;
        newImg.title = 'Vision system capture';
        newImg.loading = 'lazy';
        newImg.onerror = () => {
          newImg.style.display = 'none';
          console.warn(`Vision image not found: ${newImg.src}`);
        };
        const descEl = card.querySelector('.object-state-desc') as HTMLElement | null;
        if (descEl) descEl.parentNode!.insertBefore(newImg, descEl);
        imgEl = newImg;
      }
      if (imgEl && imgEl.src !== obj.vision_image_url) {
        imgEl.src = obj.vision_image_url;
      }
    } else if (imgEl) {
      imgEl.remove();
    }

    const stepEl2 = card.querySelector('.object-step') as HTMLElement | null;
    if (stepEl2) stepEl2.textContent = `${stepIndex + 1}/${totalSteps}`;

    card.classList.toggle('is-done', done);
  }

  private updateSubsystemGrid(): void {
    const grid = document.getElementById('subsystemGrid');
    if (!grid) return;

    // Prefer config order, but include any extra subsystems from status
    const configNames = this.state.subsystemsConfig.map((cfg) => cfg.name);
    const statusNames = Object.keys(this.state.subsystems);
    const allNames = [
      ...configNames,
      ...statusNames.filter((n) => !configNames.includes(n)),
    ];

    const countEl = document.getElementById('subsystemsCount');
    if (countEl) countEl.textContent = `${allNames.length}`;

    // Simulation mode: per-card SIM/REAL toggle (see simulation chip below).
    // The toggle is allowed exactly while Start is -- derived from the
    // broadcast workflow definition (F1), not a hardcoded state table.
    const simInfo = this.state.simulation;
    const toggleAllowed = simInfo?.enabled
      ? deriveButtonRules(this.state.workflowStateMachine, this.state.workflowState).start
      : false;

    // Incremental update: reuse the existing cards (keyed by subsystem
    // name). A full innerHTML rebuild on every status broadcast resets
    // hover/focus states and visibly flickers the whole panel.
    const existingCards = new Map<string, HTMLElement>();
    for (const child of grid.children) {
      if (child instanceof HTMLElement && child.dataset.subsystemName) {
        existingCards.set(child.dataset.subsystemName, child);
      }
    }

    if (allNames.length === 0) {
      grid.innerHTML = '';
      grid.appendChild(el('div', 'empty-hint', 'No subsystems configured'));
      return;
    }

    const orderedCards: HTMLElement[] = [];
    for (const name of allNames) {
      const config = this.state.subsystemsConfig.find((cfg) => cfg.name === name);
      const info = this.state.subsystems[name];
      const state = info?.state || 'offline';
      const tone = subsystemTone(info);
      const displayName = config?.display_name || name;
      const description = info?.state_description || '';

      let card = existingCards.get(name);
      if (!card) {
        card = this.createSubsystemCard(name, displayName, config?.required ?? false, simInfo);
        grid.appendChild(card);
      } else {
        existingCards.delete(name);
      }
      orderedCards.push(card);

      // Update the mutable bits in place
      const dot = card.querySelector('.subsystem-dot');
      if (dot) dot.className = `subsystem-dot tone-${tone}`;
      const stateEl = card.querySelector('.subsystem-state');
      if (stateEl) {
        stateEl.textContent = state;
        stateEl.className = `subsystem-state tone-${tone}`;
      }
      const descEl = card.querySelector('.subsystem-state-desc');
      if (description) {
        if (descEl) descEl.textContent = description;
        else card.appendChild(el('div', 'subsystem-state-desc', description));
      } else if (descEl) {
        descEl.remove();
      }

      const chip = card.querySelector('.sim-toggle') as HTMLButtonElement | null;
      if (simInfo?.enabled && chip) {
        const isSimulated = simInfo.simulated.includes(name);
        chip.textContent = isSimulated ? 'SIM' : 'REAL';
        chip.className = `sim-toggle${isSimulated ? ' is-sim' : ' is-real'}`;
        chip.disabled = !toggleAllowed;
        chip.title = toggleAllowed
          ? isSimulated
            ? 'Simulated by its simulated process -- click to use the real subsystem'
            : 'Served by the real subsystem -- click to simulate it'
          : 'Simulation can only be changed before starting the workflow';
      }
    }

    // Drop cards of subsystems that no longer exist
    for (const [, oldCard] of existingCards) {
      oldCard.remove();
    }

    // Reorder only when the order actually differs (appendChild moves nodes)
    let orderChanged = orderedCards.length !== grid.children.length;
    if (!orderChanged) {
      for (let i = 0; i < orderedCards.length; i++) {
        if (grid.children[i] !== orderedCards[i]) {
          orderChanged = true;
          break;
        }
      }
    }
    if (orderChanged) {
      for (const card of orderedCards) {
        grid.appendChild(card);
      }
    }
  }

  private createSubsystemCard(
    name: string,
    displayName: string,
    required: boolean,
    simInfo: { enabled: boolean; simulated: string[] } | null | undefined
  ): HTMLElement {
    const card = el('div', 'subsystem-card');
    card.dataset.subsystemName = name;
    card.title = 'Click to view state machine and MQTT traffic';

    const top = el('div', 'subsystem-top');
    top.appendChild(el('span', 'subsystem-dot'));
    const nameEl = el('span', 'subsystem-name', displayName);
    if (required) {
      const badge = el('span', 'required-badge', '*');
      badge.title = 'Required subsystem';
      nameEl.appendChild(badge);
    }
    top.appendChild(nameEl);

    // Simulation mode: SIM/REAL toggle chip on the card. Clicking it
    // switches this subsystem between its simulated process and the real
    // hardware, but only before the workflow starts (the backend enforces
    // the same rule). Clicking the rest of the card still opens the
    // inspector.
    if (simInfo?.enabled) {
      const isSimulated = simInfo.simulated.includes(name);
      const chip = el(
        'button',
        `sim-toggle${isSimulated ? ' is-sim' : ' is-real'}`,
        isSimulated ? 'SIM' : 'REAL',
      ) as HTMLButtonElement;
      chip.type = 'button';
      chip.title = isSimulated
        ? 'Simulated by its simulated process -- click to use the real subsystem'
        : 'Served by the real subsystem -- click to simulate it';
      chip.addEventListener('click', (e) => {
        e.stopPropagation(); // do not open the inspector
        this.toggleSubsystemSimulation(name);
      });
      top.appendChild(chip);
    }

    card.appendChild(top);
    card.appendChild(el('span', 'subsystem-state'));
    card.appendChild(el('div', 'subsystem-state-desc'));

    card.addEventListener('click', () => this.openDetail('subsystem', name));
    return card;
  }

  /** Subsystems panel header: show the simulation summary in simulation mode. */
  private updateSimulationBadge(): void {
    const badge = document.getElementById('simModeBadge');
    if (!badge) return;
    const simInfo = this.state.simulation;
    if (!simInfo?.enabled) {
      badge.hidden = true;
      badge.textContent = '';
      return;
    }
    // Same name set as the grid: config order + any extra from status
    const configNames = this.state.subsystemsConfig.map((cfg) => cfg.name);
    const names = [
      ...configNames,
      ...Object.keys(this.state.subsystems).filter((n) => !configNames.includes(n)),
    ];
    const simulated = names.filter((n) => simInfo.simulated.includes(n)).length;
    badge.hidden = false;
    badge.textContent = `simulation · ${simulated}/${names.length}`;
    badge.title =
      'Launched with --simulation: click the SIM/REAL chip on each subsystem card to decide which subsystems run as simulated processes (only before starting the workflow)';
  }

  /**
   * Mirror the backend's alias constraint (global.yaml alias_pattern, F7)
   * on the input: the length limit is derived from the pattern's quantifier
   * ({1,64} -> maxLength 64).
   */
  private updateAliasInputConstraint(): void {
    const input = document.getElementById('aliasInput') as HTMLInputElement | null;
    if (!input) return;
    const m = this.state.aliasPattern.match(/\{\d+,(\d+)\}/);
    if (m) input.maxLength = parseInt(m[1], 10);
  }

  /** Keep the alias-assignment object selector in sync with tracked objects. */
  private updateAliasSelect(): void {
    const select = document.getElementById('aliasObjectSelect') as HTMLSelectElement | null;
    if (!select) return;
    const objects = this.state.objects;
    const current = select.value;

    // Rebuild the options only when the object id set changed: rebuilding
    // on every broadcast resets the element's hover/focus state and makes
    // the control flicker.
    const signature = objects.map((o) => o.object_id).join('|');
    if (select.dataset.signature === signature) {
      if (current !== select.value) select.value = current;
      return;
    }
    select.dataset.signature = signature;

    select.innerHTML = '';
    if (objects.length === 0) {
      const opt = el('option', undefined, '-- no objects --');
      opt.value = '';
      opt.disabled = true;
      select.appendChild(opt);
      select.disabled = true;
      return;
    }
    select.disabled = false;
    for (const obj of objects) {
      const opt = el('option', undefined, obj.object_id);
      opt.value = obj.object_id;
      select.appendChild(opt);
    }
    if (objects.some((o) => o.object_id === current)) {
      select.value = current;
    }
  }

  private updateActionButtons(): void {
    // Operator button matrix derived from the broadcast workflow definition
    // (workflow.yaml states + metadata.operator_events, F1).
    const rules = deriveButtonRules(
      this.state.workflowStateMachine,
      this.state.workflowState,
    );
    const startBtn = document.getElementById('btnStart') as HTMLButtonElement | null;
    const pauseBtn = document.getElementById('btnPause') as HTMLButtonElement | null;
    const resumeBtn = document.getElementById('btnResume') as HTMLButtonElement | null;
    const stopBtn = document.getElementById('btnStop') as HTMLButtonElement | null;
    const resetBtn = document.getElementById('btnReset') as HTMLButtonElement | null;

    if (startBtn) startBtn.disabled = !rules.start;
    if (pauseBtn) pauseBtn.disabled = !rules.pause;
    if (resumeBtn) resumeBtn.disabled = !rules.resume;
    if (stopBtn) stopBtn.disabled = !rules.stop;
    if (resetBtn) resetBtn.disabled = !rules.reset;
  }

  private updateConnectionIndicator(): void {
    const dot = document.getElementById('connectionDot');
    const text = document.getElementById('connectionText');
    if (dot) dot.className = `connection-dot ${this.state.connectionStatus === 'connected' ? 'connected' : ''}`;
    if (text) text.textContent = this.state.connectionStatus === 'connected' ? 'Connected' : 'Disconnected';
  }

  /** Stop/start recovery (R14): reflect the backend's persisted switch. */
  private updateScenarioSwitch(): void {
    const toggle = document.getElementById(
      'scenarioMemoryToggle',
    ) as HTMLInputElement | null;
    if (toggle && toggle.checked !== this.state.scenarioMemory) {
      toggle.checked = this.state.scenarioMemory;
    }
  }

  private updateEventLog(): void {
    const log = document.getElementById('eventLog');
    if (!log) return;
    log.innerHTML = '';

    if (this.state.logs.length === 0) {
      log.appendChild(el('div', 'log-empty', 'No events yet'));
      return;
    }

    for (const entry of this.state.logs) {
      const row = el('div', 'log-entry');
      row.appendChild(el('span', 'log-time', entry.time));
      row.appendChild(el('span', 'log-source', entry.source));
      row.appendChild(el('span', `log-msg ${entry.level}`, entry.message));
      log.appendChild(row);
    }

    log.scrollTop = log.scrollHeight;
  }

  // Public API for binding buttons
  onBindCommands(buttonSelectors: Record<string, WorkflowCommand>): void {
    for (const [selector, cmd] of Object.entries(buttonSelectors)) {
      const elBtn = document.getElementById(selector);
      if (elBtn) elBtn.addEventListener('click', () => this.sendCommand(cmd));
    }
  }
}
