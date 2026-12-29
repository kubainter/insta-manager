import { createApp, ref, computed, onMounted, onBeforeUnmount, nextTick, watch, watchEffect } from 'vue/dist/vue.esm-bundler.js';
import Sortable from 'sortablejs';

let _onUnauthorized = null;

const apiFetch = async (input, init = {}) => {
  const headers = new Headers(init.headers || {});
  headers.set('X-Insta-Manager-Client', 'local-ui');
  const res = await fetch(input, { ...init, headers, credentials: 'same-origin' });
  if (res.status === 401 && typeof input === 'string' && !input.includes('/api/auth/login')) {
    if (typeof _onUnauthorized === 'function') _onUnauthorized();
  }
  return res;
};

const readApiErrorDetail = async (res, fallbackPrefix = 'Błąd żądania') => {
  const status = res?.status || 0;
  const raw = await res.text().catch(() => '');
  if (raw) {
    try {
      const parsed = JSON.parse(raw);
      const detail = parsed?.detail;
      if (typeof detail === 'string' && detail.trim()) {
        return detail.trim();
      }
      if (Array.isArray(detail) && detail.length > 0) {
        const msgs = detail
          .map((item) => (typeof item === 'string' ? item : item?.msg || JSON.stringify(item)))
          .filter(Boolean);
        if (msgs.length > 0) {
          return msgs.join('; ');
        }
      }
    } catch (_) {
      // Non-JSON response (e.g. Cloudflare/proxy HTML error page)
    }
  }
  if (status === 524 || status === 504) {
    return `Timeout serwera/proxy (HTTP ${status}) — przekroczono czas oczekiwania na odpowiedź LLM.`;
  }
  if (status === 502 || status === 503) {
    return `Usługa tymczasowo niedostępna (HTTP ${status}) — spróbuj ponownie za chwilę.`;
  }
  if (status === 401 || status === 403) {
    return `Brak autoryzacji lub dostępu (HTTP ${status}).`;
  }
  if (status === 429) {
    const retryAfter = Number.parseInt(res?.headers?.get?.('retry-after') || '', 10);
    if (Number.isFinite(retryAfter) && retryAfter > 0) {
      return `Przekroczono limit zapytań (HTTP 429) — odczekaj ${retryAfter} s.`;
    }
    return `Przekroczono limit zapytań (HTTP 429) — odczekaj chwilę.`;
  }
  return status ? `${fallbackPrefix} (HTTP ${status}${res?.statusText ? ' ' + res.statusText : ''}).` : fallbackPrefix;
};

const app = createApp({
  setup() {
    // Navigation
    const activeTab = ref('kanban');
    const tabs = [
      { id: 'kanban', label: 'Pipeline' },
      { id: 'photo', label: 'Studio 4K' },
      { id: 'copy', label: 'Copywriter' },
      { id: 'shelf', label: 'Półka BGG' },
      { id: 'candidates', label: 'Kandydaci' },
      { id: 'forum', label: 'Forum BGG' },
      { id: 'export', label: 'Eksport' },
    ];

    const onTabKeydown = (event) => {
      const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End'];
      if (!keys.includes(event.key)) return;
      event.preventDefault();
      const currentIndex = Math.max(0, tabs.findIndex(t => t.id === activeTab.value));
      let nextIndex = currentIndex;
      if (event.key === 'ArrowRight') nextIndex = (currentIndex + 1) % tabs.length;
      if (event.key === 'ArrowLeft') nextIndex = (currentIndex - 1 + tabs.length) % tabs.length;
      if (event.key === 'Home') nextIndex = 0;
      if (event.key === 'End') nextIndex = tabs.length - 1;
      const nextTab = tabs[nextIndex];
      activeTab.value = nextTab.id;
      nextTick(() => {
        const el = document.getElementById('tab-' + nextTab.id);
        if (el) el.focus();
      });
    };

    // Active Kanban Card across the entire dashboard
    const activeKanbanCard = ref(null);

    // Readiness state for browser-driving agents (Plan 024):
    // boardLoading/boardLoaded describe the Kanban fetch lifecycle; appReady
    // flips true only after the initial data load + hash application finished.
    const boardLoading = ref(false);
    const boardLoaded = ref(false);
    const appReady = ref(false);
    const tabDataLoading = ref(false);
    const initialDataPromises = new Map();
    const boardFetchedAt = ref(null);
    const boardDragActive = ref(false);
    const boardFetchedAtLabel = computed(() => {
      if (!boardFetchedAt.value) return '—';
      return boardFetchedAt.value.toLocaleTimeString('pl-PL', { hour12: false });
    });
    const BOARD_REFRESH_INTERVAL_MS = 15000;
    let boardColumnsFingerprint = '';
    let kanbanRequestSeq = 0;
    let boardAutoRefreshInFlight = false;
    let boardRefreshTimer = null;

    // Notification toast
    const toastMessage = ref('');
    const toastType = ref('success'); // 'success' | 'error' — drives icon/color
    let toastTimer = null;
    const showToast = (msg, type = 'success') => {
      toastType.value = type === 'error' ? 'error' : 'success';
      toastMessage.value = msg;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => {
        toastMessage.value = '';
      }, 3500);
    };
    const dismissToast = () => {
      clearTimeout(toastTimer);
      toastMessage.value = '';
    };

    // ----------------------------------------------------
    // TAB 1: KANBAN
    // ----------------------------------------------------
    const kanbanColumns = [
      { key: 'ideas', title: '1. Pomysły', icon: '💡' },
      { key: 'preparing', title: '2. W przygotowaniu', icon: '📝' },
      { key: 'studio', title: '3. Studio 4K', icon: '🎨' },
      { key: 'approved', title: '4. Zatwierdzone', icon: '🔒' },
      { key: 'scheduled', title: '5. Zaplanowane', icon: '⏰' },
      { key: 'published', title: '6. Opublikowane', icon: '🚀' },
    ];

    const boardColumns = ref({
      ideas: [],
      preparing: [],
      studio: [],
      approved: [],
      scheduled: [],
      published: [],
      archived: [],
    });

    // Plan 070: rejected cards live in the 'archived' column with a reason
    const rejectedCards = computed(() => boardColumns.value.archived || []);
    const REJECTION_REASONS = [
      { key: 'no_media', label: 'Brak mediów' },
      { key: 'too_thin_evidence', label: 'Za mało dowodów' },
      { key: 'off_brand', label: 'Nie pasuje do profilu' },
      { key: 'stale', label: 'Nieaktualne' },
      { key: 'duplicate', label: 'Duplikat' },
      { key: 'cooldown', label: 'Cooldown gry' },
      { key: 'no_personal_angle', label: 'Brak osobistego kąta' },
    ];
    const getRejectionReasonLabel = (reason) => {
      const hit = REJECTION_REASONS.find((r) => r.key === reason);
      return hit ? hit.label : (reason || '');
    };
    const rejectForm = ref({ cardId: '', reason: 'off_brand', note: '' });
    const openRejectForm = (card) => {
      if (!card) return;
      rejectForm.value = { cardId: card.id, reason: 'off_brand', note: '' };
    };
    const cancelRejectForm = () => {
      rejectForm.value = { cardId: '', reason: 'off_brand', note: '' };
    };

    // Plan 064: below md the Pipeline shows one stage column at a time
    const mobileKanbanStage = ref('ideas');

    // Mobile progressive disclosure: admin/setup panels stay available without
    // pushing the primary task several screens down on phones.
    const shelfImportMobileOpen = ref(false);
    const personaReviewMobileOpen = ref(false);
    const briefConsoleMobileOpen = ref(false);

    // Plan 071: read-only summary of items needing operator attention
    const attention = ref(null);
    const attentionExpanded = ref(false);
    const attentionTotal = computed(() => attention.value?.counts?.total || 0);
    const attentionHasItems = computed(() => attentionTotal.value > 0);
    const fetchAttention = async () => {
      try {
        const res = await apiFetch('/api/pipeline/attention');
        if (res.ok) attention.value = await res.json();
      } catch (err) {
        console.error('Attention fetch failed:', err);
      }
    };

    // Plan 005: Per-card details expansion state (local UI only)
    const expandedCardDetails = ref({});
    const toggleCardDetails = (cardId) => {
      expandedCardDetails.value = {
        ...expandedCardDetails.value,
        [cardId]: !expandedCardDetails.value[cardId],
      };
    };

    const STAGE_LABELS = {
      ideas: 'Pomysł',
      preparing: 'W przygotowaniu',
      studio: 'Studio',
      approved: 'Zatwierdzone',
      scheduled: 'Zaplanowane',
      published: 'Opublikowane',
      archived: 'Odrzucone',
    };
    const studioStagePills = [
      { key: 'ideas', label: 'Pomysł' },
      { key: 'preparing', label: 'W przygotowaniu' },
      { key: 'studio', label: 'Studio' },
    ];
    const getStageLabel = (status) => STAGE_LABELS[status] || status || 'Nieznany';
    const AGENT_STAGES = ['ideas', 'preparing', 'studio'];
    const canEditCard = (card) => {
      if (!card || card.status === 'published' || card.post?.publish_status === 'published') return false;
      if (isAgent.value) {
        return AGENT_STAGES.includes(card.status) && !card.post?.is_approved && !card.post?.scheduled_for && !card.scheduled_for;
      }
      return true;
    };
    const activeCardReadOnly = computed(() => !!activeKanbanCard.value && !canEditCard(activeKanbanCard.value));
    const getPrevStage = (status, card = null) => {
      if (card && !canEditCard(card)) return null;
      if (status === 'published' || status === 'archived') return null;
      if (isAgent.value && !AGENT_STAGES.includes(status)) return null;
      const idx = kanbanColumns.findIndex((c) => c.key === status);
      return idx > 0 ? kanbanColumns[idx - 1].key : null;
    };
    const getNextStage = (status, card = null) => {
      if (card && !canEditCard(card)) return null;
      if (status === 'published' || status === 'archived') return null;
      if (isAgent.value && !AGENT_STAGES.includes(status)) return null;
      if (isAgent.value && status === 'studio') return null;
      const idx = kanbanColumns.findIndex((c) => c.key === status);
      return idx >= 0 && idx < kanbanColumns.length - 1 ? kanbanColumns[idx + 1].key : null;
    };
    const stepCardStage = async (card, direction) => {
      if (!card || !canEditCard(card)) return;
      const target = direction < 0 ? getPrevStage(card.status, card) : getNextStage(card.status, card);
      if (!target) return;
      await moveCard(card.id, target);
    };
    const HANDOFF_META = {
      ready_for_review: { label: 'Gotowe do przeglądu', shortLabel: 'Do przeglądu', cls: 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30' },
      blocked_needs_decision: { label: 'Zablokowane — potrzebuję decyzji', shortLabel: 'Potrzebuję decyzji', cls: 'bg-amber-500/15 text-amber-300 border border-amber-500/30' },
      needs_decision: { label: 'Zablokowane — potrzebuję decyzji', shortLabel: 'Potrzebuję decyzji', cls: 'bg-amber-500/15 text-amber-300 border border-amber-500/30' },
      propose_discard: { label: 'Do odrzucenia', shortLabel: 'Do odrzucenia', cls: 'bg-rose-500/15 text-rose-400 border border-rose-500/30' },
      reject: { label: 'Do odrzucenia', shortLabel: 'Do odrzucenia', cls: 'bg-rose-500/15 text-rose-400 border border-rose-500/30' },
    };
    const getHandoffBadge = (card) => {
      const state = card?.handoff_state || card?.post?.handoff_state || null;
      const hit = state ? HANDOFF_META[state] : null;
      return hit ? { label: hit.shortLabel, fullLabel: hit.label, cls: hit.cls } : null;
    };
    const getHandoffLabel = (state) => (state && HANDOFF_META[state] ? HANDOFF_META[state].label : 'Brak statusu (szkic w toku)');

    // Plan 017: Inbound Instagram comments (detail view + Kanban unread counts)
    const postComments = ref([]);
    const commentsLoading = ref(false);
    const replyDrafts = ref({});
    const cardUnread = ref({});
    const replyingCommentId = ref(null);

    const fetchUnreadCounts = async () => {
      try {
        const res = await apiFetch('/api/comments/unread');
        if (res.ok) {
          cardUnread.value = await res.json();
        }
      } catch (err) {
        console.debug('fetchUnreadCounts skipped:', err);
      }
    };

    const loadPostComments = async (postId) => {
      if (!postId) {
        postComments.value = [];
        return;
      }
      commentsLoading.value = true;
      try {
        const res = await apiFetch(`/api/posts/${postId}/comments`);
        if (res.ok) {
          const data = await res.json();
          postComments.value = data.comments || [];
        }
        if (!isAgent.value) {
          await apiFetch(`/api/posts/${postId}/comments/mark-read`, { method: 'POST' });
        }
        if (cardUnread.value[postId]) {
          const next = { ...cardUnread.value };
          delete next[postId];
          cardUnread.value = next;
        }
      } catch (err) {
        console.error('Error loading post comments:', err);
      } finally {
        commentsLoading.value = false;
      }
    };

    const sendReply = async (commentId) => {
      const msg = (replyDrafts.value[commentId] || '').trim();
      if (!msg) return;
      replyingCommentId.value = commentId;
      try {
        const res = await apiFetch(`/api/comments/${commentId}/reply`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ message: msg }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(`Błąd odpowiedzi (${res.status}): ${data.detail || 'nieznany błąd'}`);
          return;
        }
        postComments.value = postComments.value.map((c) =>
          c.comment_id === commentId ? { ...c, replied: true, reply_comment_id: data.reply_id } : c
        );
        replyDrafts.value = { ...replyDrafts.value, [commentId]: '' };
        showToast('Odpowiedź została opublikowana na Instagramie');
      } catch (err) {
        showToast(`Błąd sieci przy odpowiedzi: ${err}`);
      } finally {
        replyingCommentId.value = null;
      }
    };

    // Plan 018: Post metrics snapshots history (detail view only)
    const metricsHistory = ref(null);

    const loadMetricsHistory = async (postId) => {
      if (!postId) {
        metricsHistory.value = null;
        return;
      }
      try {
        const res = await apiFetch(`/api/posts/${postId}/metrics-history`);
        if (res.ok) {
          metricsHistory.value = await res.json();
        }
      } catch (err) {
        console.debug('loadMetricsHistory skipped:', err);
      }
    };

    const getMetricsPickups = (publishedAt) => {
      const snaps = metricsHistory.value?.snapshots || [];
      if (!snaps.length || !publishedAt) return null;
      const pubMs = new Date(publishedAt).getTime();
      if (Number.isNaN(pubMs)) return null;

      const pick = (targetHours, minHours, maxHours) => {
        let best = null;
        let bestDiff = Infinity;
        for (const s of snaps) {
          const ms = new Date(s.captured_at).getTime();
          if (Number.isNaN(ms)) continue;
          const ageH = (ms - pubMs) / 3600000;
          if (ageH < minHours || ageH > maxHours) continue;
          const diff = Math.abs(ageH - targetHours);
          if (diff < bestDiff) {
            bestDiff = diff;
            best = s;
          }
        }
        return best;
      };

      return [
        { label: '1h', snap: pick(1, 0.5, 4) },
        { label: '24h (D1)', snap: pick(24, 12, 36) },
        { label: 'Dzień 7', snap: pick(168, 156, 180) },
        { label: 'Dzień 30', snap: pick(720, 708, 732) },
      ];
    };

    const showNewCardModal = ref(false);
    const newCardTitle = ref('');
    const newCardGameId = ref('');
    const newCardDraftNotes = ref('');
    const newCardIsTest = ref(false);

    const findCardById = (cardId) => {
      for (const key of Object.keys(boardColumns.value)) {
        const found = (boardColumns.value[key] || []).find(c => c.id === cardId);
        if (found) return found;
      }
      return null;
    };


    let sortables = [];
    let lastGateToastAt = 0;
    const gateToast = (msg) => {
      const now = Date.now();
      if (now - lastGateToastAt > 1500) {
        showToast(msg);
        lastGateToastAt = now;
      }
    };

    // Client-side mirror of the server move-gates (server still validates —
    // this just cancels the drag early with a helpful toast).
    const moveGateMessage = (card, targetCol) => {
      const post = card && card.post;
      if (card && card.status === 'archived') {
        return 'Kartę z Odrzuconych przywróć akcją Przywróć.';
      }
      if (targetCol === 'archived') {
        return 'Aby odrzucić kartę, użyj akcji Odrzuć z powodem.';
      }
      if (card && card.status === 'published' && targetCol !== 'published') {
        return 'Post jest już opublikowany — cofanie etapu zafałszuje pipeline.';
      }
      if (targetCol === 'approved') {
        const hasCaption = post && ((post.caption || post.generated_caption || '').trim());
        return hasCaption ? null : 'Kolumna "Zatwierdzone" wymaga treści podpisu — najpierw wygeneruj caption.';
      }
      if (targetCol === 'scheduled') {
        const issues = post ? (post.publish_issues || []) : ['Brak powiązanego posta.'];
        if (!(post && post.scheduled_for) && !(card && card.scheduled_for)) {
          issues.push('Brak daty publikacji — użyj pola planowania na karcie.');
        }
        return issues.length ? issues[0] : null;
      }
      if (targetCol === 'published') {
        return (post && post.is_approved) ? null : '"Opublikowane" wymaga zatwierdzonego posta.';
      }
      return null;
    };


    const initSortable = () => {
      nextTick(() => {
        sortables.forEach(s => {
          try { s.destroy(); } catch (_) {}
        });
        sortables = [];
        kanbanColumns.forEach(col => {
          const el = document.getElementById('kanban-col-' + col.key);
          if (!el) return;
          const agentColumnLocked = isAgent.value && !AGENT_STAGES.includes(col.key);
          const s = new Sortable(el, {
            group: agentColumnLocked
              ? { name: 'kanban-pipeline', pull: false, put: false }
              : 'kanban-pipeline',
            sort: !agentColumnLocked,
            filter: 'button, select, input, textarea, .kanban-card-locked',
            preventOnFilter: false,
            animation: 150,
            ghostClass: 'opacity-40',
            chosenClass: 'border-brand-gold',
            dragClass: 'shadow-2xl',
            draggable: '.kanban-card:not(.kanban-card-locked)',
            onMove: (evt) => {
              const targetCol = evt.to.getAttribute('data-col');
              const cardId = evt.dragged.getAttribute('data-card-id');
              const card = findCardById(cardId);
              if (card && !canEditCard(card)) return false;
              if (isAgent.value && (!AGENT_STAGES.includes(targetCol) || (card && !AGENT_STAGES.includes(card.status)))) return false;
              const msg = moveGateMessage(card, targetCol);
              if (msg) {
                gateToast(`Nie można: ${msg}`);
                return false;
              }
              return true;
            },
            onStart: () => {
              boardDragActive.value = true;
            },
            onEnd: async (evt) => {
              boardDragActive.value = false;
              try {
                const cardId = evt.item.getAttribute('data-card-id');
                const targetCol = evt.to.getAttribute('data-col');
                const newIndex = evt.newIndex;
                if (cardId && targetCol) {
                  await moveCardDirect(cardId, targetCol, newIndex);
                }
              } finally {
                boardDragActive.value = false;
                nextTick(() => {
                  boardDragActive.value = false;
                });
              }
            }
          });
          sortables.push(s);
        });
      });
    };

    const syncActiveCardFromBoard = () => {
      if (!activeKanbanCard.value) return;
      for (const colKey of Object.keys(boardColumns.value)) {
        const found = (boardColumns.value[colKey] || []).find(c => c.id === activeKanbanCard.value.id);
        if (found) {
          activeKanbanCard.value = found;
          selectedGameId.value = found.board_game_id || '';
          copySelectedGameId.value = found.board_game_id || '';
          if (found.post) {
            if (!creatorNotes.value && found.post.draft_notes) {
              creatorNotes.value = found.post.draft_notes;
            }
            if (found.post.thumbnail_url) {
              renderedSpotlightUrl.value = found.post.thumbnail_url;
            }
            if (!activeCaption.value && (found.post.generated_caption || found.post.caption)) {
              activeCaption.value = found.post.generated_caption || found.post.caption;
            }
            if (!threadsCaption.value && found.post.threads_caption) {
              threadsCaption.value = found.post.threads_caption;
            }
            if (!firstComment.value && found.post.first_comment) {
              firstComment.value = found.post.first_comment;
            }
          }
          break;
        }
      }
    };

    const fetchKanban = async ({ silent = false } = {}) => {
      fetchUnreadCounts();
      const requestSeq = ++kanbanRequestSeq;
      if (!silent) boardLoading.value = true;
      try {
        const res = await apiFetch('/api/kanban');
        if (!res.ok) throw new Error(`kanban fetch failed: ${res.status}`);
        const data = await res.json();
        if (requestSeq !== kanbanRequestSeq) return; // a newer fetch won the race
        const nextColumns = data.columns || {};
        const nextFingerprint = JSON.stringify(nextColumns);
        if (nextFingerprint !== boardColumnsFingerprint) {
          boardColumns.value = nextColumns;
          boardColumnsFingerprint = nextFingerprint;
          syncActiveCardFromBoard();
          initSortable();
        }
        boardFetchedAt.value = new Date();
        fetchAttention();
      } catch (err) {
        console.error('Error fetching kanban:', err);
      } finally {
        if (!silent) boardLoading.value = false;
        boardLoaded.value = true;
      }
    };

    const openNewCardModal = () => {
      void loadDataOnce('games', fetchGames);
      newCardTitle.value = '';
      newCardGameId.value = '';
      newCardDraftNotes.value = '';
      newCardIsTest.value = false;
      showNewCardModal.value = true;
    };

    const submitNewCard = async () => {
      if (!newCardTitle.value.trim()) return;
      try {
        const res = await apiFetch('/api/kanban', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            title: newCardTitle.value.trim(),
            board_game_id: newCardGameId.value || null,
            status: 'ideas',
            draft_notes: newCardDraftNotes.value.trim() || null,
            is_test: !!newCardIsTest.value,
          }),
        });
        const createdCard = await res.json();
        showNewCardModal.value = false;
        showToast('Dodano nową kartę do pomysłów');
        await fetchKanban();
        // Activate the new card and pre-fill Studio & Copywriter
        setActiveCard(createdCard, null);
      } catch (err) {
        console.error('Error creating card:', err);
      }
    };

    const showEditCardModal = ref(false);
    const editCardData = ref({ id: '', post_id: '', title: '', board_game_id: '', draft_notes: '', media_format: '', recommended_format: '', graphic_hook: '' });

    const openEditCardModal = (card) => {
      void loadDataOnce('games', fetchGames);
      editCardData.value = {
        id: card.id,
        post_id: card.post ? card.post.id : '',
        title: card.title,
        board_game_id: card.board_game_id || '',
        draft_notes: card.post ? (card.post.draft_notes || '') : '',
        media_format: card.media_format || '',
        recommended_format: card.recommended_format || '',
        graphic_hook: card.graphic_hook || ''
      };
      showEditCardModal.value = true;
    };

    const submitEditCard = async () => {
      if (!editCardData.value.title.trim()) {
        showToast('Tytuł nie może być pusty');
        return;
      }
      try {
        await apiFetch(`/api/kanban/${editCardData.value.id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            title: editCardData.value.title.trim(),
            board_game_id: editCardData.value.board_game_id || null,
            media_format: editCardData.value.media_format || null,
            recommended_format: editCardData.value.recommended_format || null,
            graphic_hook: editCardData.value.graphic_hook.trim() || null
          })
        });
        if (editCardData.value.post_id) {
          await apiFetch(`/api/posts/${editCardData.value.post_id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              draft_notes: editCardData.value.draft_notes.trim()
            })
          });
        }
        showEditCardModal.value = false;
        showToast('Zapisano zmiany w pomysle');
        await fetchKanban();

        // If this is the active card, update form fields too
        if (activeKanbanCard.value && activeKanbanCard.value.id === editCardData.value.id) {
          if (editCardData.value.board_game_id) {
            selectedGameId.value = editCardData.value.board_game_id;
            copySelectedGameId.value = editCardData.value.board_game_id;
          }
          creatorNotes.value = editCardData.value.draft_notes.trim();
        }
      } catch (err) {
        console.error('Error editing card:', err);
      }
    };

    const moveCardDirect = async (cardId, newStatus, newOrder = 0) => {
      try {
        const res = await apiFetch(`/api/kanban/${cardId}/move`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status: newStatus, column_order: newOrder }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const msg = Array.isArray(data.detail) ? data.detail.join(' ') : (data.detail || 'nieznany błąd');
          showToast(`Nie można przenieść: ${msg}`);
          await fetchKanban(); // revert the DOM move Sortable already did
          return;
        }
        showToast(`Przeniesiono do: ${newStatus}`);
        await fetchKanban();
      } catch (err) {
        console.error('Error moving card:', err);
        await fetchKanban();
      }
    };

    const moveCard = async (cardId, newStatus) => {
      await moveCardDirect(cardId, newStatus, 0);
    };

    const postponeCard = async (cardId) => {
      try {
        await apiFetch(`/api/kanban/${cardId}/postpone`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ hours: 24 }),
        });
        showToast('Przesunięto publikację o +24h');
        await fetchKanban();
      } catch (err) {
        console.error('Error postponing card:', err);
      }
    };

    const rejectCard = async (cardId, reason, note = '') => {
      try {
        const res = await apiFetch(`/api/kanban/${cardId}/reject`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason, note: (note || '').trim() || null }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const msg = Array.isArray(data.detail) ? data.detail.join(' ') : (data.detail || 'nieznany błąd');
          showToast(`Nie udało się odrzucić: ${msg}`);
          return false;
        }
        cancelRejectForm();
        showToast('Odrzucono kartę');
        if (activeKanbanCard.value && activeKanbanCard.value.id === cardId) {
          activeKanbanCard.value = null;
        }
        await fetchKanban();
        return true;
      } catch (err) {
        console.error('Error rejecting card:', err);
        showToast('Nie udało się odrzucić karty');
        return false;
      }
    };

    const restoreCard = async (cardId) => {
      try {
        const res = await apiFetch(`/api/kanban/${cardId}/restore`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const msg = Array.isArray(data.detail) ? data.detail.join(' ') : (data.detail || 'nieznany błąd');
          showToast(`Nie udało się przywrócić: ${msg}`);
          return;
        }
        showToast('Przywrócono kartę do Pomysłów');
        await fetchKanban();
      } catch (err) {
        console.error('Error restoring card:', err);
        showToast('Nie udało się przywrócić karty');
      }
    };

    const purgeCard = async (cardId) => {
      if (!confirm('Trwale usunąć kartę? Tej operacji nie można cofnąć.')) return;
      try {
        const res = await apiFetch(`/api/kanban/${cardId}/purge`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const msg = Array.isArray(data.detail) ? data.detail.join(' ') : (data.detail || 'nieznany błąd');
          showToast(`Nie udało się usunąć: ${msg}`);
          return;
        }
        showToast('Trwale usunięto kartę');
        if (activeKanbanCard.value && activeKanbanCard.value.id === cardId) {
          activeKanbanCard.value = null;
        }
        await fetchKanban();
      } catch (err) {
        console.error('Error purging card:', err);
        showToast('Nie udało się usunąć karty');
      }
    };

    const duplicateCard = async (cardId, mode = 'draft') => {
      try {
        const res = await apiFetch(`/api/kanban/${cardId}/duplicate`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode }),
        });
        if (!res.ok) throw new Error('duplicate failed');
        const created = await res.json();
        await fetchKanban();
        showToast(
          mode === 'radar'
            ? 'Zduplikowano kartę jako Radar — kopia w Pomysłach'
            : 'Zduplikowano kartę — kopia w kolumnie Pomysły'
        );
        if (created && created.id) {
          setActiveCard(created, null);
        }
      } catch (err) {
        console.error('Error duplicating card:', err);
        showToast('Nie udało się zduplikować karty');
      }
    };

    // Plan 072: quick action — flip the card to Threads-only (no IG media
    // needed). The backend syncs post.publish_targets to ["threads"].
    const setThreadsOnly = async (card) => {
      if (!card) return;
      try {
        const res = await apiFetch(`/api/kanban/${card.id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ media_format: 'threads_only', recommended_format: 'threads' }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          const msg = Array.isArray(data.detail) ? data.detail.join(' ') : (data.detail || 'nieznany błąd');
          showToast(`Nie udało się ustawić trybu Threads-only: ${msg}`);
          return;
        }
        showToast('Ustawiono tylko Threads — cele publikacji: Threads');
        await fetchKanban();
        if (activeKanbanCard.value && activeKanbanCard.value.id === card.id) {
          const updated = findCardById(card.id);
          if (updated) activeKanbanCard.value = updated;
        }
      } catch (err) {
        console.error('Threads-only failed:', err);
        showToast('Błąd ustawiania trybu Threads-only');
      }
    };

    const formatDateTime = (isoStr) => {
      if (!isoStr) return '';
      try {
        const d = new Date(isoStr);
        return d.toLocaleDateString('pl-PL', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
      } catch {
        return isoStr;
      }
    };
    const formatDateTimeWithSeconds = (isoStr) => {
      if (!isoStr) return '';
      try {
        const d = new Date(isoStr);
        if (Number.isNaN(d.getTime())) return isoStr;
        return d.toLocaleString('pl-PL', {
          year: 'numeric', month: '2-digit', day: '2-digit',
          hour: '2-digit', minute: '2-digit', second: '2-digit',
        });
      } catch {
        return isoStr;
      }
    };

    // ----------------------------------------------------
    // UNIFIED ACTIVE CARD MANAGEMENT (UX Core)
    // ----------------------------------------------------
    const getActivePostId = async () => {
      if (!activeKanbanCard.value) return null;
      if (activeKanbanCard.value.post && activeKanbanCard.value.post.id) {
        return activeKanbanCard.value.post.id;
      }
      if (activeKanbanCard.value.id) {
        try {
          const pRes = await apiFetch(`/api/posts/by-card/${activeKanbanCard.value.id}`);
          if (pRes.ok) {
            const pData = await pRes.json();
            activeKanbanCard.value.post = pData;
            return pData.id;
          }
        } catch (_) {}
      }
      return null;
    };

    const putPostUpdate = async (postId, payload) => {
      const res = await apiFetch(`/api/posts/${postId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (res.status === 409) {
        // Body is readable only once — readApiErrorDetail consumes it, so
        // parse the conflict detail manually here.
        const raw = await res.text().catch(() => '');
        let detail = null;
        try { detail = JSON.parse(raw)?.detail; } catch (_) {}
        if (detail && typeof detail === 'object' && detail.code === 'media_paths_conflict') {
          // Forced refetch: getActivePostId() returns the cached post.id
          // WITHOUT refetching when post exists — call by-card directly.
          try {
            if (activeKanbanCard.value?.id) {
              const pRes = await apiFetch(`/api/posts/by-card/${activeKanbanCard.value.id}`);
              if (pRes.ok) activeKanbanCard.value.post = await pRes.json();
            }
          } catch (_) {}
          showToast('Multimedia zmieniły się w innej sesji — odświeżono, powtórz operację', 'error');
          return null;
        }
        showToast(typeof detail === 'string' ? detail : (detail?.message || 'Nie udało się zapisać posta'), 'error');
        return null;
      }
      if (!res.ok) {
        showToast(await readApiErrorDetail(res, 'Nie udało się zapisać posta'), 'error');
        return null;
      }
      return res;
    };

    const setActiveCard = async (card, targetTab = 'photo') => {
      postComments.value = [];
      metricsHistory.value = null;
      if (card && card.post && card.post.permalink && card.post.id) {
        loadPostComments(card.post.id);
        loadMetricsHistory(card.post.id);
      }
      if (!card) return;
      activeKanbanCard.value = card;

      // 1. Sync Game to Studio 4K & Copywriter (always reset if null/empty)
      selectedGameId.value = card.board_game_id || '';
      copySelectedGameId.value = card.board_game_id || '';
      try {
        copyGameRef.value = card.game_ref ? JSON.parse(card.game_ref) : null;
      } catch {
        copyGameRef.value = null;
      }
      bggSearchQuery.value = copyGameRef.value ? copyGameRef.value.name : '';
      bggSearchResults.value = [];

      // Content angle + VERSUS opponent (angle_ref='bgg:<id>' -> resolve snapshot)
      contentAngle.value = card.content_angle || '';
      graphicHook.value = card.graphic_hook || '';
      radarCategory.value = card.source_candidate?.source_type || 'community_activity';
      if (card.media_format === 'template_radar') {
        studioMode.value = 'radar';
      } else if (card.media_format === 'own_photo') {
        studioMode.value = 'feed';
      }
      versusGame.value = null;
      versusQuery.value = '';
      versusResults.value = [];
      if (card.content_angle === 'VERSUS' && (card.angle_ref || '').startsWith('bgg:')) {
        try {
          const res = await apiFetch(`/api/bgg/resolve?bgg_id=${encodeURIComponent(card.angle_ref.slice(4))}`);
          if (res.ok) {
            versusGame.value = await res.json();
            versusQuery.value = versusGame.value.name;
          }
        } catch (err) {
          console.error('Versus game resolve failed:', err);
        }
      }

      // Reset transitory UI states to prevent leakage across cards
      generatedHooks.value = null;
      hookDiversityWarnings.value = [];
      maxHookSimilarity.value = 0;
      renderedMockupUrl.value = null;
      validationMessage.value = '';
      pendingCaptionProposal.value = null;
      captionUndoSnapshot.value = null;
      captionConflict.value = null;
      captionBaseVersion.value = null;
      clearTimeout(captionSaveTimer);
      clearTimeout(threadsSaveTimer);

      // Ensure post object exists on card
      if (!card.post && card.id) {
        try {
          const pRes = await apiFetch(`/api/posts/by-card/${card.id}`);
          if (pRes.ok) {
            card.post = await pRes.json();
            if (activeKanbanCard.value && activeKanbanCard.value.id === card.id) {
              activeKanbanCard.value.post = card.post;
            }
          }
        } catch (err) {
          console.error('Error fetching post for card:', err);
        }
      }

      captionBaseVersion.value = card.post && typeof card.post.caption_version === 'number'
        ? card.post.caption_version
        : null;

      // 2. Sync Post content into Studio & Copywriter
      if (card.post) {
        creatorNotes.value = card.post.draft_notes || '';
        activeCaption.value = card.post.generated_caption || card.post.caption || '';
        threadsCaption.value = card.post.threads_caption || '';
        firstComment.value = card.post.first_comment || '';
        selectedHookVariant.value = card.post.hook_type || 'situational';

        // thumbnail_url may be a render OR a processed feed photo — only
        // restore the composition view for actual template renders.
        if (card.post.thumbnail_url && (card.post.thumbnail_url.includes('spotlight_') || card.post.thumbnail_url.includes('radar_'))) {
          renderedSpotlightUrl.value = card.post.thumbnail_url;
        } else {
          renderedSpotlightUrl.value = '';
        }

        if (card.post.media_paths && card.post.media_paths.length > 0) {
          const firstPath = card.post.media_paths[0];
          // Studio edits the lossless master, never the already-exported
          // processed JPEG — otherwise every re-edit re-compresses and
          // re-crops the previous generation (plan 074).
          let sourcePath = firstPath;
          if ((firstPath.split('/').pop() || '').startsWith('processed_')) {
            try {
              const mRes = await apiFetch(`/api/photo/master?image_path=${encodeURIComponent(firstPath)}`);
              if (mRes.ok) {
                const mData = await mRes.json();
                if (mData.master_path) sourcePath = mData.master_path;
              }
            } catch (err) {
              console.error('Master resolve error:', err);
            }
          }
          uploadedImagePath.value = sourcePath;
          uploadedImageName.value = sourcePath.split('/').pop() || sourcePath;
          photoPreviewUrl.value = firstPath.startsWith('/') ? firstPath : '/' + firstPath;
          // Restore the cropper source for previously uploaded stills
          if (!/\.(mp4|mov|m4v)$/i.test(firstPath)) {
            uploadedImageUrl.value = photoPreviewUrl.value;
            const nat = new Image();
            nat.onload = () => {
              cropImgNatural.value = { w: nat.naturalWidth, h: nat.naturalHeight };
              nextTick(measureCropFrame);
            };
            nat.src = uploadedImageUrl.value;
          } else {
            uploadedImageUrl.value = '';
          }
          cropZoom.value = 1;
          cropCx.value = 0.5;
          cropCy.value = 0.5;
          cropTouched.value = false;
          resetPerspective();
        } else {
          uploadedImagePath.value = '';
          uploadedImageName.value = '';
          photoPreviewUrl.value = '';
          uploadedImageUrl.value = '';
        }
      } else {
        creatorNotes.value = '';
        activeCaption.value = '';
        threadsCaption.value = '';
        firstComment.value = '';
        selectedHookVariant.value = 'situational';
        renderedSpotlightUrl.value = '';
        uploadedImagePath.value = '';
        uploadedImageName.value = '';
        photoPreviewUrl.value = '';
        uploadedImageUrl.value = '';
      }

      // 3. Switch Tab if requested
      if (targetTab) {
        activeTab.value = targetTab;
      }

      showToast(`Pracujesz nad postem: „${card.title}”`);
    };

    const clearActiveCard = () => {
      captionConflict.value = null;
      captionBaseVersion.value = null;
      clearTimeout(captionSaveTimer);
      clearTimeout(threadsSaveTimer);
      activeKanbanCard.value = null;
      showToast('Odłączono aktywny post');
    };

    const openAttentionCard = async (item) => {
      if (!item || !item.card_id) return;
      let card = findCardById(item.card_id);
      if (!card) {
        await fetchKanban();
        card = findCardById(item.card_id);
      }
      if (!card) {
        showToast('Nie znaleziono karty na tablicy');
        return;
      }
      await setActiveCard(card, 'copy');
    };

    // ----------------------------------------------------
    // TAB: CONTENT CANDIDATES / EDITORIAL INBOX
    // ----------------------------------------------------
    const candidates = ref([]);
    const candidatesLoading = ref(false);
    const selectedCandidateId = ref('');
    const selectedCandidate = ref(null);
    const editorialContext = ref(null);
    const candidateFilters = ref({
      status: '',
      relation_to_shelf: '',
      source_type: '',
      time_sensitivity: '',
      due_only: true,
    });
    const candidateDecision = ref({
      action: 'promote',
      content_angle: '',
      recommended_format: 'photo',
      media_format: 'own_photo',
      graphic_hook: '',
      rejection_reason: '',
      decision_note: '',
      defer_until: '',
      evidence_request: '',
      evidence_owner: 'system',
      evidence_due_at: '',
      target_candidate_id: '',
    });
    const candidateDecisionLoading = ref(false);
    const candidateDecisionProblem = computed(() => {
      const d = candidateDecision.value;
      const c = selectedCandidate.value;
      if (!selectedCandidateId.value) return 'Wybierz kandydata z kolejki.';
      if (!c) return '';
      if (c.status === 'promoted' || c.promoted_card_id) return 'Kandydat został już wybrany do Pipeline.';
      if (['rejected', 'expired'].includes(c.status) && d.action !== 'merge') {
        return 'Dla kandydata w stanie końcowym dostępne jest tylko scalenie.';
      }
      if (d.action === 'reject' && !d.rejection_reason) return 'Wybierz strukturalny powód odrzucenia.';
      if (d.action === 'merge' && !d.target_candidate_id) return 'Wybierz kandydata docelowego do scalenia.';
      if (d.action === 'defer') {
        if (!d.defer_until) return 'Wskaż datę powrotu kandydata do kolejki.';
        const until = new Date(d.defer_until);
        if (Number.isNaN(until.getTime()) || until.getTime() <= Date.now()) return 'Data powrotu musi być w przyszłości.';
      }
      if (d.action === 'needs_evidence' && !d.evidence_request.trim()) return 'Opisz, jakich dowodów brakuje.';
      if (d.action === 'promote' && !d.media_format) return 'Wybierz format mediów karty.';
      return '';
    });
    const mergeTargetCandidates = computed(() =>
      candidates.value.filter((candidate) =>
        candidate.id !== selectedCandidateId.value
        && !['promoted', 'rejected', 'expired'].includes(candidate.status)
      )
    );

    const candidateStatusLabels = {
      new: 'Nowy', triaged: 'Triaged', needs_evidence: 'Brakuje dowodów',
      deferred: 'Odroczony', promoted: 'Wybrany', rejected: 'Odrzucony', expired: 'Wygasły',
    };
    const candidateRelationLabels = { owned: 'Półka', adjacent: 'Powiązany', external: 'Zewnętrzny' };
    const candidateSourceLabels = {
      forum_drama: 'Drama forum', forum_discussion: 'Dyskusja forum', solo_community: 'Solo community', crowdfunding: 'Crowdfunding',
      fan_scenario: 'Fan scenario', publisher_news: 'Wydawca', bgg_hotness: 'BGG Hotness',
      shelf_activity: 'Aktywność półki', community_activity: 'Społeczność',
    };
    const candidateTimeLabels = { urgent_48h: '48h', timely_7d: '7 dni', evergreen: 'Evergreen' };
    const candidateMediaLabels = {
      own_photos_available: 'własne zdjęcia',
      needs_capture: 'trzeba zrobić zdjęcia',
      cover_only: 'tylko okładka',
      external_only: 'brak własnych mediów',
    };
    const candidateStatusClass = (status) => ({
      new: 'bg-ig-faint text-ig-bright border-ig/30',
      needs_evidence: 'bg-amber-500/10 text-amber-300 border-amber-500/25',
      deferred: 'bg-neutral-700/40 text-neutral-300 border-subtle',
      promoted: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/25',
      rejected: 'bg-red-500/10 text-red-300 border-red-500/25',
      expired: 'bg-neutral-800 text-neutral-400 border-subtle',
      triaged: 'bg-blue-500/10 text-blue-300 border-blue-500/25',
    }[status] || 'bg-elevated text-neutral-300 border-subtle');

    const onCandidateStatusFilterChange = () => {
      if (['promoted', 'rejected', 'expired'].includes(candidateFilters.value.status)) {
        candidateFilters.value.due_only = false;
      }
      fetchCandidates();
    };

    const fetchCandidates = async () => {
      candidatesLoading.value = true;
      try {
        const params = new URLSearchParams();
        const f = candidateFilters.value;
        if (f.status) params.set('status', f.status);
        if (f.relation_to_shelf) params.set('relation_to_shelf', f.relation_to_shelf);
        if (f.source_type) params.set('source_type', f.source_type);
        if (f.time_sensitivity) params.set('time_sensitivity', f.time_sensitivity);
        if (f.due_only && !['promoted', 'rejected', 'expired'].includes(f.status)) params.set('due_only', 'true');
        params.set('limit', '80');
        const res = await apiFetch(`/api/candidates?${params.toString()}`);
        if (res.ok) {
          const body = await res.json();
          candidates.value = Array.isArray(body) ? body : (body.candidates || []);
        } else {
          showToast('Nie udało się pobrać kandydatów');
        }
      } catch (err) {
        console.error('Error fetching candidates:', err);
        showToast('Nie udało się pobrać kandydatów');
      } finally {
        candidatesLoading.value = false;
      }
    };

    const fetchEditorialContext = async () => {
      try {
        const res = await apiFetch('/api/editorial/context');
        if (res.ok) editorialContext.value = await res.json();
        else showToast('Nie udało się pobrać kontekstu redakcyjnego');
      } catch (err) {
        console.error('Error fetching editorial context:', err);
        showToast('Nie udało się pobrać kontekstu redakcyjnego');
      }
    };

    const selectCandidate = async (candidate) => {
      selectedCandidateId.value = candidate.id;
      candidateDecision.value = {
        action: 'promote',
        content_angle: candidate.suggested_angle || '',
        recommended_format: 'photo',
        media_format: candidate.relation_to_shelf === 'external' ? 'template_radar' : 'own_photo',
        graphic_hook: candidate.title || '',
        rejection_reason: '',
        decision_note: '',
        defer_until: '',
        evidence_request: '',
        evidence_owner: 'system',
        evidence_due_at: '',
        target_candidate_id: '',
      };
      try {
        const res = await apiFetch(`/api/candidates/${candidate.id}`);
        if (res.ok) selectedCandidate.value = await res.json();
        else selectedCandidate.value = candidate;
      } catch (err) {
        selectedCandidate.value = candidate;
      }
    };

    const openAttentionCandidates = async () => {
      activeTab.value = 'candidates';
      if (candidateFilters.value.status) {
        candidateFilters.value.status = '';
        await fetchCandidates();
      }
      const first = attention.value?.candidates_above_threshold?.[0];
      if (!first) return;
      const found = candidates.value.find((c) => c.id === first.candidate_id);
      if (found) await selectCandidate(found);
    };

    const submitCandidateDecision = async () => {
      if (!selectedCandidateId.value) return;
      const problem = candidateDecisionProblem.value;
      if (problem) {
        showToast(problem);
        return;
      }
      candidateDecisionLoading.value = true;
      try {
        const d = candidateDecision.value;
        const payload = {
          action: d.action,
          decision_note: d.decision_note.trim() || null,
        };
        if (d.action === 'promote' || d.action === 'promote_as_threads_only') {
          payload.content_angle = d.content_angle || null;
          payload.recommended_format = d.action === 'promote_as_threads_only' ? 'threads' : (d.recommended_format || null);
          payload.media_format = d.action === 'promote_as_threads_only' ? 'threads_only' : (d.media_format || null);
          payload.graphic_hook = d.graphic_hook.trim() || null;
        }
        if (d.action === 'reject') payload.rejection_reason = d.rejection_reason || null;
        if (d.action === 'merge') payload.target_candidate_id = d.target_candidate_id || null;
        if (d.action === 'defer' && d.defer_until) payload.defer_until = new Date(d.defer_until).toISOString();
        if (d.action === 'needs_evidence') {
          payload.evidence_request = d.evidence_request.trim() || null;
          payload.evidence_owner = d.evidence_owner || 'system';
          if (d.evidence_due_at) payload.evidence_due_at = new Date(d.evidence_due_at).toISOString();
        }
        const rand = (globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function')
          ? globalThis.crypto.randomUUID()
          : Math.random().toString(36).slice(2);
        const key = `ui-candidate-${selectedCandidateId.value}-${Date.now()}-${rand}`;
        const res = await apiFetch(`/api/candidates/${selectedCandidateId.value}/decide`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
          body: JSON.stringify(payload),
        });
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          showToast(`Decyzja odrzucona: ${body.detail || 'nieznany błąd'}`);
          return;
        }
        showToast(body.card_id ? 'Kandydat wybrany — karta utworzona w Pipeline' : 'Decyzja kandydata zapisana');
        selectedCandidate.value = body.candidate || selectedCandidate.value;
        fetchAttention();
        await fetchCandidates();
        await fetchEditorialContext();
        if (body.card_id) await fetchKanban();
      } catch (err) {
        console.error('Candidate decision error:', err);
        showToast('Nie udało się zapisać decyzji');
      } finally {
        candidateDecisionLoading.value = false;
      }
    };

    const formatConfidence = (value) => Math.round(((Number(value) || 0) * 100));
    const hasShelfContext = (context) => !!(context && Object.keys(context).length);

    const formatEvidenceUrl = (url) => {
      if (!url) return '';
      try { return new URL(url).hostname.replace(/^www\./, ''); } catch { return 'link'; }
    };

    // ----------------------------------------------------
    // TAB 2: STUDIO 4K & ZDJĘCIA
    // ----------------------------------------------------
    const uploadedImagePath = ref('');
    const uploadedImageName = ref('');
    const isVideoPath = (p) => /\.(mp4|mov|m4v)$/i.test(String(p || ''));
    const isUploadedVideo = computed(() => isVideoPath(uploadedImagePath.value));
    const uploadedVideoUrl = computed(() => {
      if (!isUploadedVideo.value || !uploadedImagePath.value) return '';
      return uploadedImagePath.value.startsWith('/') ? uploadedImagePath.value : '/' + uploadedImagePath.value;
    });
    const selectedGameId = ref('');
    const isProcessingPhoto = ref(false);
    const isRenderingSpotlight = ref(false);
    const isRenderingRadar = ref(false);
    const photoPreviewUrl = ref('');
    const renderedSpotlightUrl = ref('');
    const graphicHook = ref('');
    const radarCategory = ref('community_activity');
    const radarThemes = ref([]);
    const radarThemeId = ref('auto');
    const radarLayout = ref('radar_v3');

    const loadRadarThemes = async () => {
      try {
        const res = await apiFetch('/api/render/radar/themes');
        if (!res.ok) return;
        const data = await res.json();
        if (Array.isArray(data.themes)) {
          radarThemes.value = data.themes;
        }
      } catch (_e) {
        // Non-fatal: server defaults to auto theme selection from manifest.
      }
    };

    const photoSettings = ref({
      claheClip: 1.5,
      sharpenAmount: 0.6,
      denoiseStrength: 0,
      wbShift: 0,
      aspectRatio: '4:5',
    });
    // Clamp numeric enhancement inputs (Plan 024) — browser agents type exact
    // values into the paired number fields; keep them inside slider bounds.
    const clampPhotoSettings = () => {
      const s = photoSettings.value;
      const clampNum = (v, min, max, step, fallback) => {
        const n = Number(v);
        if (!Number.isFinite(n)) return fallback;
        const rounded = Math.round(n / step) * step;
        return Math.min(max, Math.max(min, Number(rounded.toFixed(2))));
      };
      s.claheClip = clampNum(s.claheClip, 1.0, 3.0, 0.1, 1.5);
      s.sharpenAmount = clampNum(s.sharpenAmount, 0.0, 2.5, 0.1, 0.6);
      s.denoiseStrength = Math.round(clampNum(s.denoiseStrength, 0, 10, 1, 0));
      s.wbShift = Math.round(clampNum(s.wbShift, -30, 30, 5, 0) / 5) * 5;
    };

    const ENHANCEMENT_PRESETS = {
      table:   { label: 'Zdjęcie stołu',  claheClip: 1.5, sharpenAmount: 0.6, denoiseStrength: 2, wbShift: 0 },
      graphic: { label: 'Grafika/tekst',  claheClip: 1.0, sharpenAmount: 0.4, denoiseStrength: 0, wbShift: 0 },
      lowlight:{ label: 'Słabe światło',  claheClip: 2.0, sharpenAmount: 0.8, denoiseStrength: 5, wbShift: 0 },
    };
    const applyEnhancementPreset = (key) => {
      const p = ENHANCEMENT_PRESETS[key];
      if (!p) return;
      photoSettings.value.claheClip = p.claheClip;
      photoSettings.value.sharpenAmount = p.sharpenAmount;
      photoSettings.value.denoiseStrength = p.denoiseStrength;
      photoSettings.value.wbShift = p.wbShift;
      clampPhotoSettings();
      if (photoOpsMode.value === 'advanced') seedOpsDraft();
      // The deep photoSettings watcher already schedules the same preview path
      // used by manual slider changes, so avoid a duplicate direct request here.
      showToast(`Preset: ${p.label}`);
    };

    const customGameTitle = ref('');
    // 'feed' = processed photo straight to the post; 'spotlight' = 4K composition
    const studioMode = ref('feed');
    const studioSteps = computed(() => {
      // feed mode: 1 upload, 2 CLAHE, 3 sharpen, 4 denoise, 5 WB, 6 format
      // spotlight mode: 1 upload, 2 game, 3 CLAHE, 4 sharpen, 5 format
      const feed = studioMode.value === 'feed';
      if (feed) return { clahe: 2, sharpen: 3, denoise: 4, wb: 5, format: 6 };
      return { game: 2, clahe: 3, sharpen: 4, format: 5 };
    });
    // Hero-box aspect inside each canvas size (from Composer4K geometry:
    // hero_w = 0.84w, hero_h = 0.52h for 4:5 and 0.48h otherwise)
    const HERO_ASPECTS = { '4:5': 1.2923, '1:1': 1.75, '1.91:1': 1.91, '9:16': 0.9844 };
    const cropAspectStr = computed(() => {
      if (studioMode.value === 'radar') return '4:5';
      return studioMode.value === 'feed'
        ? photoSettings.value.aspectRatio
        : `${HERO_ASPECTS[photoSettings.value.aspectRatio]}:1`;
    });
    const cropAspectCss = computed(() => cropAspectStr.value.replace(':', ' / '));

    // Interactive cropper state — normalized crop center (0..1) on the source
    // image plus a zoom factor. Sent to process-preview/render only once the
    // user actually touches the frame (cropTouched); until then smart-crop wins.
    const cropZoom = ref(1);
    const cropCx = ref(0.5);
    const cropCy = ref(0.5);
    const cropTouched = ref(false);
    const cropImgNatural = ref({ w: 0, h: 0 });
    const cropFrameSize = ref({ w: 0, h: 0 });
    const cropFrameRef = ref(null);
    const uploadedImageUrl = ref('');
    const isCropDragging = ref(false);
    let cropDragStart = null;
    let previewTimer = null;

    const isDraggingPhoto = ref(false);
    const uploadStatusText = ref('');
    const uploadErrorText = ref('');
    const detailPreview = ref(null);
    const detailLoading = ref(false);
    const detailPosition = ref({ x: 0.5, y: 0.5 });
    const detailSplit = ref(50);
    const detailOpen = ref(false);

    // Plan 021: Deterministic cropper helpers & pixel readout
    const setAutoCropPreset = (ratio) => {
      if (ratio === '1.91:1' && studioMode.value === 'spotlight') {
        showToast('Format poziomy nie jest obsługiwany w kompozycji spotlight — dostępny w trybie feed');
        return;
      }
      photoSettings.value.aspectRatio = ratio;
      cropCx.value = 0.5;
      cropCy.value = 0.5;
      cropZoom.value = 1;
      cropTouched.value = false;
      nextTick(() => {
        measureCropFrame();
        schedulePreview();
      });
    };

    const centerCrop = () => {
      cropCx.value = 0.5;
      cropCy.value = 0.5;
      cropTouched.value = true;
      schedulePreview();
    };

    const nudgeCrop = (dx, dy) => {
      cropCx.value = Math.min(1, Math.max(0, +(cropCx.value + dx).toFixed(3)));
      cropCy.value = Math.min(1, Math.max(0, +(cropCy.value + dy).toFixed(3)));
      cropTouched.value = true;
      schedulePreview();
    };

    const stepCropZoom = (delta) => {
      cropZoom.value = Math.min(4, Math.max(0.5, +(cropZoom.value + delta).toFixed(2)));
      cropTouched.value = true;
      schedulePreview();
    };

    const onNumericCropInput = () => {
      cropCx.value = Math.min(1, Math.max(0, Number(cropCx.value) || 0.5));
      cropCy.value = Math.min(1, Math.max(0, Number(cropCy.value) || 0.5));
      cropZoom.value = Math.min(4, Math.max(0.5, Number(cropZoom.value) || 1));
      cropTouched.value = true;
      schedulePreview();
    };

    const cropReadoutText = computed(() => {
      const { w, h } = cropImgNatural.value;
      const dims = w && h ? `${w}×${h} px` : 'brak wymiarów';
      return `Wymiary źródła: ${dims} · X=${(cropCx.value * 100).toFixed(0)}%, Y=${(cropCy.value * 100).toFixed(0)}%, Zoom=${cropZoom.value.toFixed(2)}x`;
    });

    // Plan 021: Handoff, Preflight, Dry-run, 1:1 Preview & Audit Log
    const handoffNoteInput = ref('');
    const handoffStatusText = ref('');
    const preflightData = ref(null);
    const preflightLoading = ref(false);
    const dryRunResult = ref(null);
    const dryRunLoading = ref(false);
    const previewPlatform = ref('instagram');
    const previewCaptionExpanded = ref(false);
    const auditLogOpen = ref(false);
    const auditEvents = ref([]);
    const auditLoading = ref(false);
    const auditStatusText = ref('');

    // Plan 067: one source of truth for BOTH previews — the staged proposal
    // the operator is evaluating, then the live editor text, then the saved
    // post state (fallback only, e.g. before the editor ref is populated).
    const activePreviewCaption = computed(() => {
      const proposal = pendingCaptionProposal.value;
      if (proposal && (proposal.caption || '').trim()) {
        return (proposal.caption || '').trim();
      }
      const live = (activeCaption.value || '').trim();
      if (live) return live;
      const p = activeKanbanCard.value?.post;
      return (p?.caption || p?.generated_caption || '').trim();
    });

    const activePreviewThreads = computed(() => {
      if (!activeKanbanCard.value) return '';
      // Plan 059: the Threads variant is hand-editable. `threadsCaption` is
      // synced from the post on card load / proposal apply / undo / conflict
      // resolution, so reading the live editor value keeps the Threads preview
      // in step with the textarea as the operator types.
      return (threadsCaption.value || '').trim();
    });

    // Display-only counter: while a caption proposal is staged it reflects the
    // PROPOSAL's hashtag count (what the operator is evaluating); otherwise it
    // counts hashtags in the current preview caption (plan 067: staged
    // proposal -> live editor text -> post state). Approval-gate logic must
    // keep using hashtagCountValid/activeHashtagCount (post state), never this
    // display counter.
    const activePreviewHashtagCount = computed(() => {
      if (pendingCaptionProposal.value) {
        return pendingCaptionProposal.value.hashtag_count;
      }
      const m = activePreviewCaption.value.match(/#[A-Za-z0-9_ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+/g);
      return m ? m.length : 0;
    });

    const loadPreflight = async (postId) => {
      const id = postId || activeKanbanCard.value?.post?.id;
      if (!id) { preflightData.value = null; return; }
      preflightLoading.value = true;
      try {
        const res = await apiFetch(`/api/posts/${id}/preflight`);
        if (res.ok) preflightData.value = await res.json();
      } catch (e) {
        console.warn('Preflight load failed', e);
      } finally {
        preflightLoading.value = false;
      }
    };

    const runDryRun = async () => {
      const postId = await getActivePostId();
      if (!postId) return;
      dryRunLoading.value = true;
      try {
        const res = await apiFetch(`/api/posts/${postId}/dry-run`, { method: 'POST' });
        const data = await res.json();
        dryRunResult.value = res.ok ? data : { ok: false, blocking_issues: [data.detail || 'Błąd dry-run'], warnings: [] };
        await loadPreflight(postId);
        if (auditLogOpen.value) await loadAuditLog(postId);
      } catch (e) {
        dryRunResult.value = { ok: false, blocking_issues: [String(e)], warnings: [] };
      } finally {
        dryRunLoading.value = false;
      }
    };

    const toggleIsTestCard = async (checked) => {
      const postId = await getActivePostId();
      if (!postId) return;
      const res = await apiFetch(`/api/posts/${postId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_test: !!checked }),
      });
      if (res.ok) {
        const updated = await res.json();
        if (activeKanbanCard.value?.post) activeKanbanCard.value.post.is_test = updated.is_test;
        handoffStatusText.value = updated.is_test
          ? 'Oznaczono jako kartę testową (dry-run) — blokada publikacji na żywo aktywna.'
          : 'Zdjęto oznaczenie karty testowej.';
      }
    };

    const saveHandoff = async (nextState) => {
      const postId = await getActivePostId();
      if (!postId) return;
      const payload = { operator_note: handoffNoteInput.value };
      if (nextState !== undefined) payload.handoff_state = nextState;
      const res = await apiFetch(`/api/posts/${postId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        const updated = await res.json();
        if (activeKanbanCard.value?.post) {
          activeKanbanCard.value.post.handoff_state = updated.handoff_state;
          activeKanbanCard.value.post.operator_note = updated.operator_note;
          activeKanbanCard.value.post.operator_note_author = updated.operator_note_author;
          activeKanbanCard.value.post.operator_note_at = updated.operator_note_at;
        }
        handoffStatusText.value = `Zapisano handoff (${updated.handoff_state || 'notatka'}).`;
        if (auditLogOpen.value) await loadAuditLog(postId);
      } else {
        const err = await res.json().catch(() => ({}));
        handoffStatusText.value = `Błąd zapisu handoff: ${err.detail || res.status}`;
      }
    };

    const AUDIT_ACTION_LABELS = {
      card_created: 'Utworzono kartę',
      card_updated: 'Zaktualizowano kartę',
      post_updated: 'Zaktualizowano post',
      stage_moved: 'Zmieniono etap',
      dry_run: 'Symulacja (Dry-run)',
      approved: 'Zatwierdzono post',
      unapproved: 'Cofnięto zatwierdzenie',
      auto_unapproved_on_edit: 'Auto-cofnięcie zatwierdzenia po edycji',
      scheduled: 'Zaplanowano publikację',
      unscheduled: 'Anulowano harmonogram',
      publish_started: 'Rozpoczęto publikację',
      publish: 'Opublikowano post',
      publish_failed: 'Błąd publikacji',
      reverted: 'Przywrócono wersję',
    };
    const getAuditActionLabel = (action) => AUDIT_ACTION_LABELS[action] || action || 'Nieznane zdarzenie';
    const formatAuditEventDetail = (ev) => {
      const before = ev?.before_state || {};
      const after = ev?.after_state || {};
      const parts = [];
      if ((before.card_status || after.card_status) && before.card_status !== after.card_status) {
        const from = before.card_status ? getStageLabel(before.card_status) : '—';
        const to = after.card_status ? getStageLabel(after.card_status) : '—';
        parts.push(`Etap: ${from} → ${to}`);
      }
      if (after.handoff_state && before.handoff_state !== after.handoff_state) {
        parts.push(`Handoff: ${getHandoffLabel(after.handoff_state)}`);
      }
      if (ev?.action === 'dry_run' && after.last_dry_run) {
        parts.push(`Dry-run: ${after.last_dry_run.ok ? 'OK' : 'wykryto problemy'}`);
      }
      if (ev?.action === 'publish_failed' && after.publish_error) {
        parts.push(`Błąd: ${after.publish_error}`);
      }
      if (ev?.action === 'publish' && after.permalink) {
        parts.push('Permalink zapisany po publikacji');
      }
      return parts.join(' · ');
    };

    const CAPTION_DIFF_FIELDS = [
      { key: 'caption', label: 'Opis IG' },
      { key: 'generated_caption', label: 'Wygenerowany opis' },
      { key: 'threads_caption', label: 'Wariant Threads' },
    ];
    const auditCaptionVersions = (ev) => {
      const before = ev?.before_state || {};
      const after = ev?.after_state || {};
      const field = CAPTION_DIFF_FIELDS.find((f) => (before[f.key] ?? '') !== (after[f.key] ?? ''));
      if (!field) return null;
      return {
        field: field.key,
        label: field.label,
        before: before[field.key] || '',
        after: after[field.key] || '',
        version: typeof after.caption_version === 'number' ? after.caption_version : null,
      };
    };

    // Plan 069: versioned caption history derived from the audit snapshots.
    const captionHistoryEvents = computed(() =>
      auditEvents.value
        .map((ev) => ({ ev, diff: auditCaptionVersions(ev) }))
        .filter((item) => item.diff !== null)
    );

    const captionDraftVsFinal = computed(() => {
      const post = activeKanbanCard.value?.post;
      if (!post) return null;
      const draft = (post.draft_notes || '').trim();
      const finalCaption = (post.caption || post.generated_caption || '').trim();
      if (!draft && !finalCaption) return null;
      return { draft, finalCaption };
    });

    const loadAuditLog = async (postId) => {
      const id = postId || activeKanbanCard.value?.post?.id;
      if (!id) { auditEvents.value = []; return; }
      auditLoading.value = true;
      try {
        const res = await apiFetch(`/api/posts/${id}/audit-log?limit=100`);
        if (res.ok) {
          const data = await res.json();
          auditEvents.value = Array.isArray(data) ? data : (data.events || []);
        }
      } catch (e) {
        console.warn('Audit log load failed', e);
      } finally {
        auditLoading.value = false;
      }
    };

    const toggleAuditLog = async () => {
      auditLogOpen.value = !auditLogOpen.value;
      if (auditLogOpen.value) await loadAuditLog();
    };

    const revertAuditEvent = async (eventId) => {
      const postId = activeKanbanCard.value?.post?.id;
      if (!postId || !eventId) return;
      const res = await apiFetch(`/api/posts/${postId}/revert/${eventId}`, { method: 'POST' });
      if (res.ok) {
        auditStatusText.value = 'Przywrócono stan sprzed zmiany (wymaga ponownego zatwierdzenia).';
        await fetchKanban();
        await loadAuditLog(postId);
        await loadPreflight(postId);
      } else {
        const err = await res.json().catch(() => ({}));
        auditStatusText.value = `Błąd cofania: ${err.detail || res.status}`;
      }
    };

    watch(() => activeKanbanCard.value?.post?.id, (newId) => {
      handoffNoteInput.value = activeKanbanCard.value?.post?.operator_note || '';
      handoffStatusText.value = '';
      dryRunResult.value = activeKanbanCard.value?.post?.insights?.last_dry_run || null;
      auditEvents.value = [];
      // Plan 067: the caption previews clamp per card — never carry an
      // expanded state over to another card's caption.
      previewCaptionExpanded.value = false;
      if (newId) loadPreflight(newId);
    });

    const measureCropFrame = () => {
      if (cropFrameRef.value) {
        const r = cropFrameRef.value.getBoundingClientRect();
        cropFrameSize.value = { w: r.width, h: r.height };
      }
    };

    const cropImgStyle = computed(() => {
      const { w: iw, h: ih } = cropImgNatural.value;
      const { w: fw, h: fh } = cropFrameSize.value;
      if (!iw || !fw) return { visibility: 'hidden' };
      const scale = Math.max(fw / iw, fh / ih) * cropZoom.value;
      const dw = iw * scale;
      const dh = ih * scale;
      return {
        position: 'absolute',
        left: fw / 2 - cropCx.value * dw + 'px',
        top: fh / 2 - cropCy.value * dh + 'px',
        width: dw + 'px',
        height: dh + 'px',
        maxWidth: 'none',
        maxHeight: 'none',
        cursor: isCropDragging.value ? 'grabbing' : 'grab',
        pointerEvents: 'none',
        userSelect: 'none',
      };
    });

    const clampCrop = () => {
      const { w: iw, h: ih } = cropImgNatural.value;
      const { w: fw, h: fh } = cropFrameSize.value;
      if (!iw || !fw) return;
      const scale = Math.max(fw / iw, fh / ih) * cropZoom.value;
      const halfW = fw / (2 * scale) / iw;
      const halfH = fh / (2 * scale) / ih;
      cropCx.value = Math.min(Math.max(cropCx.value, halfW), 1 - halfW);
      cropCy.value = Math.min(Math.max(cropCy.value, halfH), 1 - halfH);
    };

    const schedulePreview = () => {
      clearTimeout(previewTimer);
      previewTimer = setTimeout(() => processPhotoPreview(), 400);
    };

    const cropPointers = new Map();
    let pinchStartDist = 0;
    let pinchStartZoom = 1;

    const onCropDown = (e) => {
      if (!uploadedImageUrl.value) return;
      e.preventDefault();
      measureCropFrame();
      e.currentTarget.setPointerCapture?.(e.pointerId);
      cropPointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (cropPointers.size === 1) {
        isCropDragging.value = true;
        cropDragStart = { x: e.clientX, y: e.clientY, cx: cropCx.value, cy: cropCy.value };
      } else if (cropPointers.size === 2) {
        const pts = [...cropPointers.values()];
        pinchStartDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
        pinchStartZoom = cropZoom.value;
        isCropDragging.value = false;
        cropDragStart = null;
      }
    };

    const onCropMove = (e) => {
      if (!cropPointers.has(e.pointerId)) return;
      cropPointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (cropPointers.size === 2) {
        const pts = [...cropPointers.values()];
        const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
        if (pinchStartDist > 0) {
          cropZoom.value = Math.min(5, Math.max(0.5, pinchStartZoom * (dist / pinchStartDist)));
          clampCrop();
          cropTouched.value = true;
        }
        return;
      }
      if (!isCropDragging.value || !cropDragStart) return;
      const { w: iw, h: ih } = cropImgNatural.value;
      const { w: fw, h: fh } = cropFrameSize.value;
      if (!iw || !fw) return;
      const scale = Math.max(fw / iw, fh / ih) * cropZoom.value;
      cropCx.value = cropDragStart.cx - (e.clientX - cropDragStart.x) / scale / iw;
      cropCy.value = cropDragStart.cy - (e.clientY - cropDragStart.y) / scale / ih;
      clampCrop();
      cropTouched.value = true;
    };

    const onCropUp = (e) => {
      cropPointers.delete(e.pointerId);
      if (cropPointers.size === 0) {
        isCropDragging.value = false;
        cropDragStart = null;
        pinchStartDist = 0;
        schedulePreview();
      } else if (cropPointers.size === 1) {
        const pt = [...cropPointers.values()][0];
        cropDragStart = { x: pt.x, y: pt.y, cx: cropCx.value, cy: cropCy.value };
        isCropDragging.value = true;
        pinchStartDist = 0;
      }
    };

    const onCropWheel = (e) => {
      if (!uploadedImageUrl.value) return;
      measureCropFrame();
      cropZoom.value = Math.min(5, Math.max(0.5, cropZoom.value * Math.exp(-e.deltaY * 0.0012)));
      clampCrop();
      cropTouched.value = true;
      schedulePreview();
    };

    const resetCrop = () => {
      cropZoom.value = 1;
      cropCx.value = 0.5;
      cropCy.value = 0.5;
      cropTouched.value = false;
      processPhotoPreview();
    };

    watch(photoSettings, () => {
      nextTick(measureCropFrame);
      clampCrop();
      schedulePreview();
    }, { deep: true });

    // Plan 053: catalog load + histogram refresh triggers
    watch(uploadedImagePath, (p) => {
      if (p && !photoOpsCatalogLoaded.value) loadPhotoOpsCatalog();
    });
    watch(photoPreviewUrl, () => nextTick(updateHistogram));

    watch(studioMode, () => {
      if (studioMode.value === 'spotlight' && photoSettings.value.aspectRatio === '1.91:1') {
        photoSettings.value.aspectRatio = '4:5';
      }
      nextTick(measureCropFrame);
      clampCrop();
      schedulePreview();
    });

    const onStudioGameChange = async () => {
      copySelectedGameId.value = selectedGameId.value;
      if (activeKanbanCard.value) {
        const matchingGame = games.value.find(g => g.id === selectedGameId.value);
        activeKanbanCard.value.board_game = matchingGame || null;
        activeKanbanCard.value.board_game_id = selectedGameId.value || null;
        try {
          await apiFetch(`/api/kanban/${activeKanbanCard.value.id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ board_game_id: selectedGameId.value || null }),
          });
          await fetchKanban();
        } catch (err) {
          console.error('Error updating card game:', err);
        }
      }
    };

    // Downscale large photos in the browser before upload — a 50 MP RAW-ish
    // JPEG would decode to ~600 MB server-side and can OOM-kill a small host.
    const downscaleImage = (file, maxDim = 2000, quality = 0.92) => new Promise((resolve) => {
      const img = new Image();
      const url = URL.createObjectURL(file);
      img.onload = () => {
        URL.revokeObjectURL(url);
        const scale = Math.min(1, maxDim / Math.max(img.width, img.height));
        if (scale >= 1) { resolve(file); return; }
        const canvas = document.createElement('canvas');
        canvas.width = Math.round(img.width * scale);
        canvas.height = Math.round(img.height * scale);
        canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
        canvas.toBlob((blob) => {
          if (!blob) { resolve(file); return; }
          resolve(new File([blob], file.name.replace(/\.\w+$/, '.jpg'), { type: 'image/jpeg' }));
        }, 'image/jpeg', quality);
      };
      img.onerror = () => { URL.revokeObjectURL(url); resolve(file); };
      img.src = url;
    });

    const processPhotoFile = async (file) => {
      if (!file) return;
      if (isUploadingMedia.value) return;
      const ext = (file.name.match(/\.([a-z0-9]+)$/i)?.[1] || '').toLowerCase();
      const isVideo = file.type.startsWith('video/') || ['mp4', 'mov', 'm4v'].includes(ext);
      const isImage = file.type.startsWith('image/') || ['jpg', 'jpeg', 'png', 'webp'].includes(ext);
      if (!isImage && !isVideo) {
        showToast('Proszę wybrać plik graficzny (JPG, PNG, WEBP) lub wideo (MP4, MOV)');
        return;
      }
      // Covers the WHOLE ingest window: downscale + upload + auto-save —
      // uploadedImagePath still describes the PREVIOUS file until the
      // upload resolves, so media buttons must stay disabled meanwhile.
      isUploadingMedia.value = true;
      if (isImage) {
        try {
          file = await downscaleImage(file);
        } catch (err) {
          console.error('Downscale error:', err);
          isUploadingMedia.value = false;
          showToast('Błąd przygotowania pliku graficznego', 'error');
          return;
        }
      }
      const maxUploadBytes = isVideo ? 250 * 1024 * 1024 : 50 * 1024 * 1024;
      if (file.size > maxUploadBytes) {
        isUploadingMedia.value = false;
        uploadStatusText.value = '';
        uploadErrorText.value = `Plik jest za duży — limit to ${isVideo ? '250 MB' : '50 MB'}.`;
        showToast(uploadErrorText.value, 'error');
        return;
      }
      const formData = new FormData();
      formData.append('file', file);

      uploadStatusText.value = 'Wgrywanie pliku...';
      uploadErrorText.value = '';
      try {
        const res = await apiFetch('/api/photo/upload', {
          method: 'POST',
          body: formData,
        });
        if (!res.ok) {
          const detail = await readApiErrorDetail(res, 'Błąd uploadu');
          uploadStatusText.value = '';
          uploadErrorText.value = detail;
          showToast(detail, 'error');
          return;
        }
        const data = await res.json();
        uploadedImagePath.value = data.file_path;
        uploadedImageName.value = data.filename;
        lastSlideSourcePath.value = '';
        uploadStatusText.value = `Wgrano: ${data.filename}${data.width ? ` (${data.width}×${data.height}px)` : ''}`;
        if (data.media_kind === 'video') {
          uploadedImageUrl.value = '';
          const videoDuration = data.duration_s ? ` (${data.duration_s}s)` : '';
          if (carouselMediaCount.value > 0) {
            showToast(`Wgrano klip wideo${videoDuration} — kliknij „Dodaj slajd do karuzeli”, aby dołączyć`);
          } else {
            showToast(`Wgrano klip wideo${videoDuration} — publikacja jako Reel lub 1. slajd karuzeli`);
          }
        } else {
          uploadedImageUrl.value = '/' + data.file_path;
          const nat = new Image();
          nat.onload = () => {
            cropImgNatural.value = { w: nat.naturalWidth, h: nat.naturalHeight };
            nextTick(measureCropFrame);
          };
          nat.src = uploadedImageUrl.value;
          cropZoom.value = 1;
          cropCx.value = 0.5;
          cropCy.value = 0.5;
          cropTouched.value = false;
          resetPerspective();
          if (data.width && data.width < 1080) {
            showToast(`⚠️ Wgrano zdjęcie, ale ma tylko ${data.width}×${data.height}px — feed wyświetla ~1080px, będzie rozmyte`);
          } else {
            showToast('Wgrano zdjęcie komponentów');
          }
          await applyAutoPlan();
        }

        // Auto-save uploaded image to active card's post — first media only.
        // When slides already exist the upload stays a Studio candidate;
        // slides are managed via "Dodaj slajd" / the slide panel, and a
        // whole-array rewrite here would be a no-op 409 magnet.
        const postId = await getActivePostId();
        if (postId) {
          const existing = (activeKanbanCard.value?.post?.media_paths || []).filter(Boolean);
          if (existing.length === 0) {
            const saveRes = await putPostUpdate(postId, {
              media_paths: [data.file_path],
              base_media_paths: existing,
            });
            if (!saveRes) return;
            if (activeKanbanCard.value) {
              if (!activeKanbanCard.value.post) activeKanbanCard.value.post = {};
              activeKanbanCard.value.post.media_paths = [data.file_path];
              if (activeKanbanCard.value.status === 'ideas') {
                await moveCardDirect(activeKanbanCard.value.id, 'preparing', 0);
              } else {
                await fetchKanban();
              }
            }
          }
        }
      } catch (err) {
        console.error('Upload error:', err);
        uploadStatusText.value = '';
        uploadErrorText.value = 'Błąd podczas wgrywania pliku — sprawdź połączenie.';
        showToast(uploadErrorText.value, 'error');
      } finally {
        isUploadingMedia.value = false;
        await refreshAuthQuotas();
      }
    };

    const uploadPhoto = async (e) => {
      const file = e.target.files ? e.target.files[0] : null;
      if (file) {
        await processPhotoFile(file);
      }
      if (e.target) e.target.value = '';
    };

    const handlePhotoDrop = async (e) => {
      isDraggingPhoto.value = false;
      const file = e.dataTransfer?.files?.[0];
      if (file) {
        await processPhotoFile(file);
      }
    };

    const buildPhotoPayload = () => ({
      image_path: uploadedImagePath.value,
      clahe_clip: photoSettings.value.claheClip,
      apply_clahe: photoSettings.value.claheClip > 1.0,
      sharpen_amount: photoSettings.value.sharpenAmount,
      denoise_strength: photoSettings.value.denoiseStrength,
      wb_shift: photoSettings.value.wbShift,
      aspect_ratio: photoSettings.value.aspectRatio,
      crop_aspect: cropAspectStr.value,
      ...(cropTouched.value
        ? { crop_zoom: cropZoom.value, crop_cx: cropCx.value, crop_cy: cropCy.value }
        : {}),
      // Plan 053: ops stack — compiled basic ops, user draft in advanced mode,
      // plus the perspective quad when the picker is active. Omitted entirely
      // when the catalog failed and mode is basic -> pure legacy request.
      ...(photoOpsCatalogLoaded.value || photoOpsMode.value === 'advanced'
        ? { ops: [...perspectiveOps(), ...effectiveOps()] }
        : {}),
    });

    const processPhotoPreview = async () => {
      if (!uploadedImagePath.value || isUploadedVideo.value) return;
      isProcessingPhoto.value = true;
      try {
        const res = await apiFetch('/api/photo/process-preview', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(buildPhotoPayload()),
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(`Błąd podglądu: ${data.detail || res.status}`);
          return;
        }
        photoPreviewUrl.value = data.preview_url + '?t=' + Date.now();
      } catch (err) {
        console.error('Preview error:', err);
      } finally {
        isProcessingPhoto.value = false;
      }
    };

    const refreshDetailPreview = async () => {
      if (!uploadedImagePath.value || isUploadedVideo.value) return;
      detailLoading.value = true;
      try {
        const res = await apiFetch('/api/photo/detail-preview', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            ...buildPhotoPayload(),
            detail_cx: detailPosition.value.x,
            detail_cy: detailPosition.value.y,
          }),
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(`Błąd podglądu 100%: ${data.detail || 'nieznany'}`);
          return;
        }
        const stamp = Date.now();
        detailPreview.value = {
          before_url: `${data.before_url}?t=${stamp}`,
          after_url: `${data.after_url}?t=${stamp}`,
          size: data.size,
        };
      } catch (err) {
        console.error('Detail preview error:', err);
        showToast('Błąd podglądu 100%');
      } finally {
        detailLoading.value = false;
      }
    };

    const openDetailPreview = async () => {
      if (!uploadedImagePath.value || isUploadedVideo.value) return;
      detailOpen.value = true;
      await refreshDetailPreview();
    };

    const pickDetailPosition = async (e) => {
      const target = e.currentTarget;
      if (!target || !target.clientWidth || !target.clientHeight) return;
      detailPosition.value = {
        x: Math.min(1, Math.max(0, e.offsetX / target.clientWidth)),
        y: Math.min(1, Math.max(0, e.offsetY / target.clientHeight)),
      };
      if (detailOpen.value) {
        await refreshDetailPreview();
      }
    };

    // Deterministic auto-plan: fills sliders + cropper frame after upload.
    // The plan is the same shape the Vision Director will emit, so the UI
    // applies both identically.
    const applyAutoPlan = async () => {
      if (!uploadedImagePath.value || isUploadedVideo.value) return;
      try {
        const res = await apiFetch('/api/photo/auto-plan', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            image_path: uploadedImagePath.value,
            aspect_ratio: photoSettings.value.aspectRatio,
            crop_aspect: cropAspectStr.value,
          }),
        });
        const data = await res.json();
        if (res.ok && data.plan) {
          const p = data.plan;
          photoSettings.value.claheClip = p.apply_clahe ? p.clahe_clip_limit : 1.0;
          photoSettings.value.sharpenAmount = p.unsharp_strength;
          photoSettings.value.denoiseStrength = p.denoise_strength;
          photoSettings.value.wbShift = p.color_temperature_shift;
          clampPhotoSettings();
          if (photoOpsMode.value === 'advanced') seedOpsDraft();
          if (Array.isArray(p.crop_box_normalized) && p.crop_box_normalized.length === 4) {
            const [ymin, xmin, ymax, xmax] = p.crop_box_normalized;
            const { w: iw, h: ih } = cropImgNatural.value;
            const boxW = (xmax - xmin) * iw;
            const boxH = (ymax - ymin) * ih;
            if (iw && ih && boxW > 0 && boxH > 0) {
              const [aw, ah] = cropAspectStr.value.split(':').map(parseFloat);
              const baseW = Math.min(iw, ih * (aw / ah));
              cropZoom.value = Math.min(5, Math.max(1, baseW / boxW));
              cropCx.value = (xmin + xmax) / 2;
              cropCy.value = (ymin + ymax) / 2;
              cropTouched.value = true; // plan's crop must reach process-* payloads
              clampCrop();
            }
          }
        }
      } catch (err) {
        console.error('Auto-plan error:', err);
      }
      await processPhotoPreview();
    };

    // One-shot gray-world white balance — reuses auto-plan but applies only
    // the temperature shift.
    const autoWhiteBalance = async () => {
      if (!uploadedImagePath.value || isUploadedVideo.value) return;
      try {
        const res = await apiFetch('/api/photo/auto-plan', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            image_path: uploadedImagePath.value,
            crop_aspect: cropAspectStr.value,
          }),
        });
        const data = await res.json();
        if (res.ok && data.plan) {
          photoSettings.value.wbShift = data.plan.color_temperature_shift;
          clampPhotoSettings();
          const s = photoSettings.value.wbShift;
          showToast(`Auto-WB: ${s > 0 ? '+' : ''}${s}${s === 0 ? ' (obraz neutralny)' : ''}`);
        }
      } catch (err) {
        console.error('Auto-WB error:', err);
      }
    };

    // ---- Plan 053: ops catalog, advanced ops draft, perspective picker, histogram ----
    const photoOpsCatalog = ref([]);
    const photoOpsCatalogLoaded = ref(false);
    const photoOpsCatalogLoading = ref(false);
    const photoOpsCatalogError = ref(false);
    let photoOpsCatalogPromise = null;
    const photoOpsMode = ref('basic');        // 'basic' | 'advanced'
    const photoOpsDraft = ref(null);          // null = compiled basic ops
    const perspectiveQuad = ref(null);        // null | [[x,y]×4] TL,TR,BR,BL normalized
    const perspectiveMode = ref(false);
    const photoHistogram = ref(null);
    const histCanvasRef = ref(null);
    const opsJsonText = ref({});              // 'opId.param' -> raw invalid JSON buffer
    const opsJsonErrors = ref({});            // 'opId.param' -> true while invalid

    const PERSPECTIVE_LABELS = ['Lewy górny', 'Prawy górny', 'Prawy dolny', 'Lewy dolny'];

    // Plan 061: the catalog is a static capability registry — it does not
    // need an uploaded photo. Returns a shared promise resolving to whether
    // the catalog is loaded, so concurrent callers (upload watch, mode click,
    // retry) await the same request and failures are observable.
    const loadPhotoOpsCatalog = () => {
      if (photoOpsCatalogLoaded.value) return Promise.resolve(true);
      if (photoOpsCatalogPromise) return photoOpsCatalogPromise;
      photoOpsCatalogLoading.value = true;
      photoOpsCatalogError.value = false;
      photoOpsCatalogPromise = (async () => {
        try {
          const res = await apiFetch('/api/photo/ops');
          if (res.ok) {
            const data = await res.json();
            photoOpsCatalog.value = Array.isArray(data.ops) ? data.ops : [];
            photoOpsCatalogLoaded.value = true;
            return true;
          }
          photoOpsCatalogError.value = true;
        } catch (err) {
          console.error('Ops catalog error:', err);
          photoOpsCatalogError.value = true;
        } finally {
          photoOpsCatalogLoading.value = false;
          photoOpsCatalogPromise = null;
        }
        return false;
      })();
      return photoOpsCatalogPromise;
    };

    const opsCatalogById = computed(() =>
      Object.fromEntries(photoOpsCatalog.value.map(o => [o.id, o]))
    );
    // Geometry-stage ops are framing, not grading — the perspective picker
    // owns them; they must never come from the ops draft (double-warp guard).
    const isFramingOp = (opId) => opsCatalogById.value[opId]?.stage === 'geometry';
    const hasPerspectiveOp = computed(() => !!opsCatalogById.value['geometry.perspective']);

    const compileBasicOps = () => [
      { op: 'denoise.fastnlm', enabled: true,
        params: { strength: Math.round(Number(photoSettings.value.denoiseStrength) || 0) } },
      { op: 'color.wb_clahe', enabled: true,
        params: {
          wb_shift: Math.round(Number(photoSettings.value.wbShift) || 0),
          clahe_clip: Number(photoSettings.value.claheClip) || 1.0,
          apply_clahe: photoSettings.value.claheClip > 1.0,
        } },
      { op: 'enhance.unsharp', enabled: true,
        params: { amount: Number(photoSettings.value.sharpenAmount) || 0 } },
    ];

    const seedParamValue = (p) => {
      if (p.default !== undefined && p.default !== null) return p.default;
      if (p.type === 'bool') return false;
      if (p.type === 'select' && Array.isArray(p.options) && p.options.length) return p.options[0];
      return null; // required/complex params — filled via JSON textarea or picker
    };

    const seedOpsDraft = () => {
      const core = {
        'denoise.fastnlm': { strength: Math.round(Number(photoSettings.value.denoiseStrength) || 0) },
        'color.wb_clahe': {
          wb_shift: Math.round(Number(photoSettings.value.wbShift) || 0),
          clahe_clip: Number(photoSettings.value.claheClip) || 1.0,
          apply_clahe: photoSettings.value.claheClip > 1.0,
        },
        'enhance.unsharp': { amount: Number(photoSettings.value.sharpenAmount) || 0 },
      };
      photoOpsDraft.value = photoOpsCatalog.value.map(op => ({
        op: op.id,
        enabled: op.id in core,
        params: Object.fromEntries(
          Object.entries(op.params || {}).map(([name, p]) => [
            name,
            core[op.id]?.[name] !== undefined ? core[op.id][name] : seedParamValue(p),
          ])
        ),
      }));
    };

    const setPhotoOpsMode = async (mode) => {
      if (mode === 'advanced') {
        // Plan 061: never a silent no-op. Attempt the catalog load on click
        // even without a photo; if it fails the mode still switches and the
        // panel shows an inline error with a retry button.
        if (!photoOpsCatalogLoaded.value) await loadPhotoOpsCatalog();
        photoOpsMode.value = 'advanced';
        if (photoOpsCatalogLoaded.value && !Array.isArray(photoOpsDraft.value)) seedOpsDraft();
      } else {
        photoOpsMode.value = 'basic';
      }
    };

    // Plan 061: if the catalog arrives while the advanced panel is already
    // open (click-to-load without a photo, or retry after a failure), seed
    // the draft so the panel's v-model bindings hit real draft entries.
    watch(photoOpsCatalogLoaded, (loaded) => {
      if (loaded && photoOpsMode.value === 'advanced' && !Array.isArray(photoOpsDraft.value)) {
        seedOpsDraft();
      }
    });

    const findOpsDraft = (opId) =>
      (photoOpsDraft.value || []).find(o => o.op === opId) || { op: opId, enabled: false, params: {} };

    const effectiveOps = () => {
      const list = (photoOpsMode.value === 'advanced' && Array.isArray(photoOpsDraft.value))
        ? photoOpsDraft.value
        : compileBasicOps();
      // Coerce int-typed params — number inputs can yield floats the strict
      // backend validator would reject with 422.
      return list
        .filter(o => !isFramingOp(o.op))
        .map(o => ({
          ...o,
          params: Object.fromEntries(
            Object.entries(o.params || {}).map(([k, v]) => [
              k,
              opsCatalogById.value[o.op]?.params?.[k]?.type === 'int' && typeof v === 'number'
                ? Math.round(v)
                : v,
            ])
          ),
        }));
    };

    const perspectiveOps = () =>
      (perspectiveMode.value && perspectiveQuad.value && hasPerspectiveOp.value)
        ? [{ op: 'geometry.perspective', enabled: true,
             params: { quad: perspectiveQuad.value.map(p => p.map(v => +v.toFixed(4))), method: 'rectify' } }]
        : [];

    // Perspective picker — quad lives outside opsDraft deliberately (framing).
    const defaultPerspectiveQuad = () => [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]];

    const togglePerspectiveMode = () => {
      if (!hasPerspectiveOp.value) return;
      perspectiveMode.value = !perspectiveMode.value;
      if (perspectiveMode.value && !perspectiveQuad.value) {
        perspectiveQuad.value = defaultPerspectiveQuad();
      }
    };

    const resetPerspective = () => {
      perspectiveQuad.value = null;
      perspectiveMode.value = false;
    };

    // Client-side sanity mirror of the backend contract: coords 0..1,
    // area > 2% of frame, convex (no bow-tie). Backend 422 is the backstop.
    const perspQuadSane = (q) => {
      if (!Array.isArray(q) || q.length !== 4) return false;
      const pts = q.map(p =>
        (Array.isArray(p) && p.length === 2) ? [+p[0], +p[1]] : null);
      if (pts.some(p => !p || !Number.isFinite(p[0]) || !Number.isFinite(p[1])
          || p[0] < 0 || p[0] > 1 || p[1] < 0 || p[1] > 1)) return false;
      let area2 = 0;
      for (let i = 0; i < 4; i++) {
        const [x1, y1] = pts[i], [x2, y2] = pts[(i + 1) % 4];
        area2 += x1 * y2 - x2 * y1;
      }
      if (Math.abs(area2) / 2 < 0.02) return false;
      const crosses = [];
      for (let i = 0; i < 4; i++) {
        const [ax, ay] = pts[i], [bx, by] = pts[(i + 1) % 4], [cx2, cy2] = pts[(i + 2) % 4];
        crosses.push((bx - ax) * (cy2 - by) - (by - ay) * (cx2 - bx));
      }
      const nz = crosses.filter(c => Math.abs(c) > 1e-9);
      return !(nz.some(c => c > 0) && nz.some(c => c < 0));
    };

    const perspFramePointToNorm = (clientX, clientY) => {
      const frame = cropFrameRef.value;
      const { w: iw, h: ih } = cropImgNatural.value;
      const { w: fw, h: fh } = cropFrameSize.value;
      if (!frame || !iw || !fw) return null;
      const r = frame.getBoundingClientRect();
      const px = clientX - r.left;
      const py = clientY - r.top;
      const scale = Math.max(fw / iw, fh / ih) * cropZoom.value;
      const dw = iw * scale;
      const dh = ih * scale;
      return [
        cropCx.value + (px - fw / 2) / dw,
        cropCy.value + (py - fh / 2) / dh,
      ];
    };

    // Normalized image coords -> % position inside the crop frame, using the
    // exact same transform as cropImgStyle (image may be zoomed/panned).
    const perspDisplayPoints = computed(() => {
      const { w: iw, h: ih } = cropImgNatural.value;
      const { w: fw, h: fh } = cropFrameSize.value;
      if (!iw || !fw || !perspectiveQuad.value) return [];
      const scale = Math.max(fw / iw, fh / ih) * cropZoom.value;
      const dw = iw * scale;
      const dh = ih * scale;
      return perspectiveQuad.value.map(([nx, ny]) => ({
        left: ((fw / 2 + (nx - cropCx.value) * dw) / fw) * 100,
        top: ((fh / 2 + (ny - cropCy.value) * dh) / fh) * 100,
      }));
    });

    const perspSvgPoints = computed(() =>
      perspDisplayPoints.value.map(p => `${p.left.toFixed(2)},${p.top.toFixed(2)}`).join(' ')
    );

    let perspDrag = null;
    const onPerspHandleDown = (i, e) => {
      if (!perspectiveQuad.value) return;
      e.stopPropagation();
      e.preventDefault();
      try { e.currentTarget.setPointerCapture?.(e.pointerId); } catch (_) { /* jsdom */ }
      perspDrag = { index: i, pointerId: e.pointerId, invalid: false };
    };
    const onPerspHandleMove = (i, e) => {
      if (!perspDrag || perspDrag.index !== i || perspDrag.pointerId !== e.pointerId) return;
      const pt = perspFramePointToNorm(e.clientX, e.clientY);
      if (!pt) return;
      const nx = Math.min(1, Math.max(0, pt[0]));
      const ny = Math.min(1, Math.max(0, pt[1]));
      const cand = perspectiveQuad.value.map((p, j) => (j === i ? [nx, ny] : p));
      if (perspQuadSane(cand)) {
        perspectiveQuad.value = cand.map(p => [+p[0].toFixed(4), +p[1].toFixed(4)]);
        perspDrag.invalid = false;
      } else {
        perspDrag.invalid = true;
      }
    };
    const onPerspHandleUp = (i, e) => {
      if (!perspDrag || perspDrag.index !== i) return;
      const wasInvalid = perspDrag.invalid;
      perspDrag = null;
      if (wasInvalid) showToast('Quad perspektywy jest degenerowany — popraw kolejność narożników');
    };
    const onPerspHandleKey = (i, e) => {
      const deltas = {
        ArrowLeft: [-0.005, 0], ArrowRight: [0.005, 0],
        ArrowUp: [0, -0.005], ArrowDown: [0, 0.005],
      };
      const d = deltas[e.key];
      if (!d || !perspectiveQuad.value) return;
      e.preventDefault();
      const cand = perspectiveQuad.value.map((p, j) =>
        j === i
          ? [Math.min(1, Math.max(0, +(p[0] + d[0]).toFixed(4))),
             Math.min(1, Math.max(0, +(p[1] + d[1]).toFixed(4)))]
          : p);
      if (perspQuadSane(cand)) perspectiveQuad.value = cand;
    };

    // Advanced-panel param helpers
    const opsParamWarn = (opId, pname) => {
      const spec = opsCatalogById.value[opId];
      const p = spec?.params?.[pname];
      const v = findOpsDraft(opId)?.params?.[pname];
      if (!p || !Array.isArray(p.recommended) || typeof v !== 'number') return '';
      const [lo, hi] = p.recommended;
      if (v < lo || v > hi) return p.note_pl || `Zalecany zakres: ${lo}–${hi}`;
      return '';
    };

    const opsParamJsonText = (opId, pname) => {
      const key = `${opId}.${pname}`;
      if (Object.prototype.hasOwnProperty.call(opsJsonText.value, key)) {
        return opsJsonText.value[key];
      }
      const v = findOpsDraft(opId)?.params?.[pname];
      return v === null || v === undefined ? '' : JSON.stringify(v);
    };

    const onOpsParamJson = (opId, pname, e) => {
      const key = `${opId}.${pname}`;
      const raw = e.target.value;
      try {
        const parsed = JSON.parse(raw);
        const draft = findOpsDraft(opId);
        if (draft && draft.params) draft.params[pname] = parsed;
        delete opsJsonText.value[key];
        delete opsJsonErrors.value[key];
      } catch (_) {
        opsJsonText.value[key] = raw;
        opsJsonErrors.value[key] = true;
      }
    };

    // Luminance histogram (F13) — client-side, luma-only, cheap
    let histogramCorsWarned = false;
    const updateHistogram = () => {
      const url = photoPreviewUrl.value;
      if (!url) { photoHistogram.value = null; return; }
      const img = new Image();
      img.onload = () => {
        try {
          const W = 512;
          const k = Math.min(1, W / img.naturalWidth);
          const w = Math.max(1, Math.round(img.naturalWidth * k));
          const h = Math.max(1, Math.round(img.naturalHeight * k));
          const cv = document.createElement('canvas');
          cv.width = w;
          cv.height = h;
          const ctx = cv.getContext('2d', { willReadFrequently: true });
          ctx.drawImage(img, 0, 0, w, h);
          const px = ctx.getImageData(0, 0, w, h).data;
          const bins = new Uint32Array(256);
          let sum = 0;
          let dark = 0;
          let bright = 0;
          const n = w * h;
          for (let i = 0; i < px.length; i += 4) {
            const l = (px[i] * 299 + px[i + 1] * 587 + px[i + 2] * 114) / 1000;
            bins[l | 0]++;
            sum += l;
            if (l < 16) dark++;
            if (l > 240) bright++;
          }
          photoHistogram.value = {
            bins,
            mean: Math.round(sum / n),
            shadows: Math.round((dark / n) * 1000) / 10,
            highlights: Math.round((bright / n) * 1000) / 10,
            max: Math.max(...bins) || 1,
          };
          nextTick(drawHistogram);
        } catch (err) {
          photoHistogram.value = null;
          if (err && err.name === 'SecurityError' && !histogramCorsWarned) {
            histogramCorsWarned = true;
            showToast('Histogram niedostępny dla obrazów z innego originu');
          }
        }
      };
      img.onerror = () => { photoHistogram.value = null; };
      img.src = url;
    };

    const drawHistogram = () => {
      const cv = histCanvasRef.value;
      const hst = photoHistogram.value;
      if (!cv || !hst) return;
      const ctx = cv.getContext('2d');
      const W = cv.width;
      const H = cv.height;
      ctx.clearRect(0, 0, W, H);
      const step = W / 256;
      for (let i = 0; i < 256; i++) {
        const bh = Math.max(1, (hst.bins[i] / hst.max) * (H - 2));
        ctx.fillStyle = (i < 8 || i > 247) ? '#f59e0b' : '#8f8f8f';
        ctx.fillRect(i * step, H - bh, Math.max(0.5, step - 0.4), bh);
      }
    };

    // Ops draft / perspective quad changes re-run the debounced preview.
    // (Registered here — the refs are declared in this block above.)
    watch(photoOpsDraft, () => schedulePreview(), { deep: true });
    watch(perspectiveQuad, () => schedulePreview(), { deep: true });

    // Carousel hint — posts with >1 media publish as a CAROUSEL container.
    const carouselMediaCount = computed(() =>
      (activeKanbanCard.value?.post?.media_paths || []).filter(Boolean).length
    );

    const isSavingPhoto = ref(false);

    // ----------------------------------------------------
    // Plan 081: Studio slide manager — state + helpers
    // ----------------------------------------------------
    const isUploadingMedia = ref(false);
    const isSavingSlides = ref(false);
    const slidePreviewIndex = ref(0);
    const slideDetails = ref({});
    const slideDetailsPostId = ref(null);
    const mediaReplacePrompt = ref(null);
    const slideConfirmDeleteIndex = ref(-1);
    const lastSlideSourcePath = ref('');
    let slideConfirmDeleteTimer = null;
    let pendingMediaResolve = null;

    const currentSlidePaths = computed(() =>
      (activeKanbanCard.value?.post?.media_paths || []).filter(Boolean)
    );
    const slideKind = (path) => (isVideoPath(path) ? 'video' : 'image');
    const slideFileName = (path) => String(path || '').split('/').pop() || '';
    const slideKindLabel = (path) => (isVideoPath(path) ? 'Wideo' : 'Zdjęcie');
    const slideUrl = (p) => (p && /^(\/|https?:\/\/)/i.test(p)) ? p : '/' + p;
    const slidePreviewPath = computed(() => currentSlidePaths.value[slidePreviewIndex.value] || '');
    // Polish plural for slide counts in modals/toasts: 1 slajd, 2-4 slajdy,
    // 5+ slajdów (with the 12-14 exception handled via mod100).
    const pluralSlajdy = (n) => {
      const m10 = n % 10, m100 = n % 100;
      if (m10 === 1 && m100 !== 11) return 'slajd';
      if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return 'slajdy';
      return 'slajdów';
    };

    const loadSlideDetails = async (force = false) => {
      const postId = activeKanbanCard.value?.post?.id;
      if (!postId) {
        slideDetails.value = {};
        slideDetailsPostId.value = null;
        return;
      }
      if (!force && slideDetailsPostId.value === postId) return;
      try {
        const res = await apiFetch(`/api/posts/${postId}/preflight`);
        if (!res.ok) return;
        const data = await res.json();
        const map = {};
        for (const item of (data?.media_checks?.items || [])) {
          const key = String(item?.path || '').replace(/^\/+/, '');
          if (key) map[key] = item;
        }
        slideDetails.value = map;
        slideDetailsPostId.value = postId;
      } catch (_) {}
    };

    const slideMeta = (path) => {
      const key = String(path || '').replace(/^\/+/, '');
      const item = slideDetails.value[key] || slideDetails.value[path] || {};
      const parts = [];
      if (item.width && item.height) parts.push(`${item.width}×${item.height}`);
      if (item.duration_s) parts.push(`${item.duration_s}s`);
      if (item.aspect_ratio) parts.push(String(item.aspect_ratio));
      return parts.join(' · ');
    };

    const saveSlides = async (newPaths) => {
      if (isSavingSlides.value || activeCardReadOnly.value) return null;
      const postId = await getActivePostId();
      if (!postId) { showToast('Brak aktywnego posta'); return null; }
      isSavingSlides.value = true;
      try {
        const res = await apiFetch(`/api/posts/${postId}/slides`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ slides: newPaths, base_slides: currentSlidePaths.value }),
        });
        if (res.status === 409) {
          // Forced refetch — getActivePostId() returns the CACHED post.id
          // when post exists; it does NOT refetch. Mirror its by-card branch.
          try {
            if (activeKanbanCard.value?.id) {
              const pRes = await apiFetch(`/api/posts/by-card/${activeKanbanCard.value.id}`);
              if (pRes.ok) activeKanbanCard.value.post = await pRes.json();
            }
          } catch (_) {}
          showToast('Slajdy zmieniły się w innej sesji — odświeżono, powtórz operację', 'error');
          return null;
        }
        if (!res.ok) {
          showToast(await readApiErrorDetail(res, 'Błąd zapisu slajdów'), 'error');
          return null;
        }
        const updated = await res.json().catch(() => null);
        if (activeKanbanCard.value?.post && updated) {
          activeKanbanCard.value.post = updated;
        } else if (activeKanbanCard.value?.post) {
          activeKanbanCard.value.post.media_paths = newPaths;
        }
        return updated || true;
      } finally {
        isSavingSlides.value = false;
      }
    };

    const moveSlide = async (index, dir) => {
      const paths = currentSlidePaths.value;
      const j = index + dir;
      if (j < 0 || j >= paths.length) return;
      const newPaths = [...paths];
      [newPaths[index], newPaths[j]] = [newPaths[j], newPaths[index]];
      if (!(await saveSlides(newPaths))) return;
    };
    const removeSlide = async (index) => {
      const newPaths = currentSlidePaths.value.filter((_, i) => i !== index);
      if (!(await saveSlides(newPaths))) return;
      const max = Math.max(0, newPaths.length - 1);
      if (slidePreviewIndex.value > max) slidePreviewIndex.value = max;
    };
    const setFirstSlide = async (index) => {
      const paths = currentSlidePaths.value;
      if (index <= 0) return;
      const newPaths = [paths[index], ...paths.slice(0, index), ...paths.slice(index + 1)];
      if (!(await saveSlides(newPaths))) return;
      slidePreviewIndex.value = 0;
    };
    const requestRemoveSlide = (index) => {
      if (slideConfirmDeleteIndex.value === index) {
        clearTimeout(slideConfirmDeleteTimer);
        slideConfirmDeleteIndex.value = -1;
        removeSlide(index);
      } else {
        slideConfirmDeleteIndex.value = index;
        clearTimeout(slideConfirmDeleteTimer);
        slideConfirmDeleteTimer = setTimeout(() => { slideConfirmDeleteIndex.value = -1; }, 3000);
      }
    };

    const askMediaReplace = ({ title, body, allowAppend = true, replaceLabel = 'Zastąp karuzelę', appendLabel }) => {
      if (mediaReplacePrompt.value) {
        // A second trigger while the modal is open must not orphan the
        // first Promise — treat it as cancel.
        showToast('Poczekaj na zakończenie bieżącej operacji');
        return Promise.resolve('cancel');
      }
      return new Promise((resolve) => {
        mediaReplacePrompt.value = { title, body, allowAppend, replaceLabel, appendLabel };
        pendingMediaResolve = resolve;
      });
    };
    const resolveMediaReplace = (choice) => {
      mediaReplacePrompt.value = null;
      const r = pendingMediaResolve; pendingMediaResolve = null;
      if (r) r(choice);
    };

    watch(() => activeKanbanCard.value?.post?.id, () => {
      if (activeKanbanCard.value?.post?.id) loadSlideDetails();
    }, { immediate: true });

    watch(() => activeKanbanCard.value?.id, () => {
      slidePreviewIndex.value = 0;
      slideConfirmDeleteIndex.value = -1;
      if (slideConfirmDeleteTimer) clearTimeout(slideConfirmDeleteTimer);
      lastSlideSourcePath.value = '';
      slideDetails.value = {};
      slideDetailsPostId.value = null;
      isUploadingMedia.value = false;
    });

    watch(() => currentSlidePaths.value.length, (len) => {
      if (slidePreviewIndex.value >= len) slidePreviewIndex.value = Math.max(0, len - 1);
    });

    // Refresh preflight meta whenever the slide SET changes (add/remove/
    // replace from ANY writer — slide ops, upload auto-save, useProcessedPhoto,
    // render auto-saves). Reorder doesn't change the joined key, so it skips
    // the fetch; slideDetailsPostId guard keeps card-switch loads on the
    // post.id watch instead of double-fetching.
    watch(() => currentSlidePaths.value.join('\n'), () => {
      const postId = activeKanbanCard.value?.post?.id;
      if (postId && slideDetailsPostId.value === postId) loadSlideDetails(true);
    });

    const useProcessedPhoto = async (appendToCarousel = false) => {
      if (!uploadedImagePath.value) return;
      if (isSavingPhoto.value) return;   // re-entrancy: a fast double-click can
                                         // fire twice before :disabled re-renders
      if (appendToCarousel && lastSlideSourcePath.value && lastSlideSourcePath.value === uploadedImagePath.value) {
        showToast('Ten slajd jest już dodany do karuzeli');
        return;
      }
      const existing = currentSlidePaths.value;
      if (appendToCarousel && existing.length >= 10) {
        showToast('Osiągnięto limit 10 slajdów');
        return;
      }
      if (!appendToCarousel && carouselMediaCount.value > 1) {
        const choice = await askMediaReplace({
          title: 'Zastąpić karuzelę?',
          body: `Obecny post ma ${carouselMediaCount.value} ${pluralSlajdy(carouselMediaCount.value)}. Zastąpienie usunie je z posta.`,
          allowAppend: true,
        });
        if (choice === 'cancel') return;
        if (choice === 'append') appendToCarousel = true;
      }
      isSavingPhoto.value = true;
      try {
        if (isUploadedVideo.value) {
          const postId = await getActivePostId();
          if (!postId) return;
          let paths = [uploadedImagePath.value];
          if (appendToCarousel) {
            if (existing.includes(uploadedImagePath.value)) {
              showToast('Ten klip wideo jest już dodany do karuzeli');
              return;
            }
            paths = [...existing, uploadedImagePath.value].slice(0, 10);
          }
          const saveRes = await putPostUpdate(postId, {
            media_paths: paths,
            base_media_paths: existing,
          });
          if (!saveRes) return;
          if (activeKanbanCard.value) {
            if (!activeKanbanCard.value.post) activeKanbanCard.value.post = {};
            activeKanbanCard.value.post.media_paths = paths;
            if (['ideas', 'preparing'].includes(activeKanbanCard.value.status)) {
              await moveCardDirect(activeKanbanCard.value.id, 'studio', 0);
            } else {
              await fetchKanban();
            }
          }
          lastSlideSourcePath.value = uploadedImagePath.value;
          if (appendToCarousel) {
            showToast(`Dodano klip wideo do karuzeli (${paths.length}/10)`);
          } else {
            showToast('Klip wideo ustawiony jako media posta');
          }
          return;
        }
        const res = await apiFetch('/api/photo/process-final', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(buildPhotoPayload()),
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(`Błąd przetwarzania: ${data.detail || 'nieznany'}`, 'error');
          return;
        }
        const postId = await getActivePostId();
        if (postId) {
          let paths = [data.file_path];
          if (appendToCarousel) {
            paths = [...existing, data.file_path].slice(0, 10); // IG carousel cap
          }
          const saveRes = await putPostUpdate(postId, {
            // Cover stays the first slide when appending to a carousel
            ...(appendToCarousel ? {} : { thumbnail_url: data.file_url }),
            media_paths: paths,
            base_media_paths: existing,
          });
          if (!saveRes) return;
          if (activeKanbanCard.value) {
            if (!activeKanbanCard.value.post) activeKanbanCard.value.post = {};
            if (!appendToCarousel) {
              activeKanbanCard.value.post.thumbnail_url = data.file_url;
            }
            activeKanbanCard.value.post.media_paths = paths;
            if (['ideas', 'preparing'].includes(activeKanbanCard.value.status)) {
              await moveCardDirect(activeKanbanCard.value.id, 'studio', 0);
            } else {
              await fetchKanban();
            }
          }
          lastSlideSourcePath.value = uploadedImagePath.value;
        }
        if (data.width && data.width < 1080) {
          showToast(`⚠️ Zdjęcie ustawione, ale wynik ma tylko ${data.width}×${data.height}px — za mało jak na feed (~1080px)`);
        } else if (appendToCarousel) {
          showToast(`Dodano slajd do karuzeli (${carouselMediaCount.value}/10)`);
        } else {
          showToast('Przetworzone zdjęcie ustawione jako media posta');
        }
      } catch (err) {
        console.error('Process-final error:', err);
        showToast('Błąd przetwarzania zdjęcia', 'error');
      } finally {
        isSavingPhoto.value = false;
      }
    };

    const renderSpotlight4K = async () => {
      if (!selectedGameId.value && !customGameTitle.value.trim()) return;
      isRenderingSpotlight.value = true;
      try {
        const res = await apiFetch('/api/render/spotlight', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            game_id: selectedGameId.value || null,
            custom_title: customGameTitle.value.trim() || null,
            hero_image_path: uploadedImagePath.value || null,
            aspect_ratio: photoSettings.value.aspectRatio,
            high_res: false,
            ...(cropTouched.value
              ? { crop_zoom: cropZoom.value, crop_cx: cropCx.value, crop_cy: cropCy.value }
              : {}),
          }),
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(`Błąd renderu: ${data.detail || 'nieznany'}`);
          return;
        }
        renderedSpotlightUrl.value = data.render_url + '?t=' + Date.now();
        showToast('Wygenerowano kompozycję 4K Spotlight!');

        // Auto-save render to active card's post!
        const postId = await getActivePostId();
        if (postId) {
          const slidesSnapshot = currentSlidePaths.value;
          let mediaPaths = [data.render_path];
          let skipPostSave = false;
          if (slidesSnapshot.length > 1) {
            const choice = await askMediaReplace({
              title: 'Render a karuzela',
              body: `Render zastąpi karuzelę (${slidesSnapshot.length} ${pluralSlajdy(slidesSnapshot.length)}) albo dołączy się jako nowy slajd.`,
              allowAppend: true,
              appendLabel: 'Dołącz render jako slajd',
            });
            if (choice === 'cancel') {
              skipPostSave = true;
            } else if (choice === 'append') {
              mediaPaths = [...slidesSnapshot, data.render_path].slice(0, 10);
            }
          }
          if (!skipPostSave) {
            const saveRes = await putPostUpdate(postId, {
              thumbnail_url: data.render_url,
              media_paths: mediaPaths,
              base_media_paths: slidesSnapshot,
            });
            if (!saveRes) return;
            if (activeKanbanCard.value) {
              if (!activeKanbanCard.value.post) activeKanbanCard.value.post = {};
              activeKanbanCard.value.post.thumbnail_url = data.render_url;
              activeKanbanCard.value.post.media_paths = mediaPaths;
              // Promote card to 'studio' if currently in 'ideas' or 'preparing'
              if (['ideas', 'preparing'].includes(activeKanbanCard.value.status)) {
                await moveCardDirect(activeKanbanCard.value.id, 'studio', 0);
              } else {
                await fetchKanban();
              }
            }
          }
        }
      } catch (err) {
        console.error('Spotlight render error:', err);
      } finally {
        isRenderingSpotlight.value = false;
      }
    };

    const renderRadarTemplate = async () => {
      const hook = graphicHook.value.trim();
      if (!hook) {
        showToast('Wpisz graphic hook dla szablonu Radar');
        return;
      }
      if (!selectedGameId.value && !customGameTitle.value.trim() && !activeKanbanCard.value) {
        showToast('Wybierz grę, wpisz tytuł albo aktywną kartę');
        return;
      }
      isRenderingRadar.value = true;
      try {
        const rawUpload = (uploadedImageUrl.value || '').split('?')[0].replace(/^\/+/, '');
        const candidateCover =
          rawUpload.startsWith('assets/uploads/') && !rawUpload.includes('/radar_')
            ? rawUpload
            : (currentSlidePaths.value || []).find(
                (p) => typeof p === 'string' && p.startsWith('assets/uploads/') && !p.includes('/radar_')
              ) || null;
        const publisherName =
          activeKanbanCard.value?.game?.publisher ||
          activeKanbanCard.value?.source_candidate?.publisher ||
          null;
        const res = await apiFetch('/api/render/radar', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            card_id: activeKanbanCard.value?.id || null,
            game_id: selectedGameId.value || null,
            custom_title: customGameTitle.value.trim() || null,
            graphic_hook: hook,
            category: radarCategory.value || 'community_activity',
            theme_id: radarThemeId.value || 'auto',
            layout: radarLayout.value || 'radar_v3',
            cover_image_path: candidateCover,
            publisher_name: publisherName,
          }),
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(`Błąd renderu Radar: ${data.detail || 'nieznany'}`);
          return;
        }
        renderedSpotlightUrl.value = data.render_url + '?t=' + Date.now();
        showToast('Wygenerowano grafikę Radar 4:5');

        try {
          if (activeKanbanCard.value?.id) {
            const cardRes = await apiFetch(`/api/kanban/${activeKanbanCard.value.id}`, {
              method: 'PUT',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                graphic_hook: hook,
                media_format: 'template_radar',
              }),
            });
            if (!cardRes.ok) throw new Error('kanban update failed');
            activeKanbanCard.value.graphic_hook = hook;
            activeKanbanCard.value.media_format = 'template_radar';
          }

          const postId = await getActivePostId();
          if (postId) {
            const slidesSnapshot = currentSlidePaths.value;
            let mediaPaths = [data.render_path];
            let skipPostSave = false;
            if (slidesSnapshot.length > 1) {
              const choice = await askMediaReplace({
                title: 'Render a karuzela',
                body: `Render zastąpi karuzelę (${slidesSnapshot.length} ${pluralSlajdy(slidesSnapshot.length)}) albo dołączy się jako nowy slajd.`,
                allowAppend: true,
                appendLabel: 'Dołącz render jako slajd',
              });
              if (choice === 'cancel') {
                skipPostSave = true;
              } else if (choice === 'append') {
                mediaPaths = [...slidesSnapshot, data.render_path].slice(0, 10);
              }
            }
            if (!skipPostSave) {
              const saveRes = await putPostUpdate(postId, {
                thumbnail_url: data.render_url,
                media_paths: mediaPaths,
                base_media_paths: slidesSnapshot,
              });
              if (!saveRes) throw new Error('post update failed');
              if (activeKanbanCard.value) {
                if (!activeKanbanCard.value.post) activeKanbanCard.value.post = {};
                activeKanbanCard.value.post.thumbnail_url = data.render_url;
                activeKanbanCard.value.post.media_paths = mediaPaths;
                if (['ideas', 'preparing'].includes(activeKanbanCard.value.status)) {
                  await moveCardDirect(activeKanbanCard.value.id, 'studio', 0);
                } else {
                  await fetchKanban();
                }
              }
            }
          }
        } catch (syncErr) {
          console.error('Radar sync error:', syncErr);
          showToast('Grafika gotowa, ale zapis karty/postu nie powiódł się — odświeżam dane');
          await fetchKanban();
        }
      } catch (err) {
        console.error('Radar render error:', err);
        showToast('Błąd renderu szablonu Radar');
      } finally {
        isRenderingRadar.value = false;
      }
    };

    // ----------------------------------------------------
    // TAB 3: ANTI-SLOP COPYWRITING
    // ----------------------------------------------------
    const copySelectedGameId = ref('');
    const creatorNotes = ref('');
    const isGeneratingHooks = ref(false);
    const generatedHooks = ref(null);
    const hookDiversityWarnings = ref([]);
    const maxHookSimilarity = ref(0);
    const selectedHookVariant = ref('situational');
    const activeCaption = ref('');
    const threadsCaption = ref('');
    const firstComment = ref('');
    const activeHashtagCount = ref(0);
    const validationMessage = ref('');
    const copyEngineStatus = ref(null);
    const selectedProvider = ref('');  // '' = auto

    // Single source for the engine status string — the dot's title/aria-label
    // AND the visible text all bind this computed so they can never diverge.
    const copyEngineStatusText = computed(() => {
      const s = copyEngineStatus.value;
      if (!s) return '';
      return s.engine === 'template-fallback'
        ? 'Szablon offline — żaden provider LLM nie był dostępny'
        : selectedProvider.value
          ? `Provider wymuszony: ${s.engine}`
          : `Auto — chain wybrał ${s.engine}`;
    });

    // Staged copy generation state (plan 039): hooks are proposals,
    // composing is explicit, and the result is only staged until applied.
    const isComposingCaption = ref(false);
    const generationPhase = ref(null);  // null | 'hooks' | 'compose'
    const generationElapsed = ref(0);
    const pendingCaptionProposal = ref(null);
    const captionUndoSnapshot = ref(null);
    const captionBaseVersion = ref(null);
    const captionConflict = ref(null);
    let generationTimer = null;

    const startGenerationPhase = (phase) => {
      generationPhase.value = phase;
      generationElapsed.value = 0;
      if (generationTimer) clearInterval(generationTimer);
      generationTimer = setInterval(() => {
        generationElapsed.value += 1;
      }, 1000);
    };

    const stopGenerationPhase = () => {
      if (generationTimer) {
        clearInterval(generationTimer);
        generationTimer = null;
      }
      generationPhase.value = null;
    };

    const clearPendingCaptionProposal = () => {
      pendingCaptionProposal.value = null;
    };

    // Caption writes to /api/posts/{id} are serialized through a FIFO chain:
    // HTTP requests can complete out of order, and a stale autosave must never
    // overwrite an explicit apply/undo write. The base version is read when the
    // queued write executes, so same-session FIFO writes chain onto the newest
    // successful server version instead of overwriting each other.
    let captionWriteChain = Promise.resolve();
    const enqueueCaptionWrite = (postId, payload, conflictSource = 'editor') => {
      const run = captionWriteChain.then(async () => {
        if (captionConflict.value) {
          return new Response(JSON.stringify({ detail: 'caption write paused until conflict resolution' }), {
            status: 409,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (captionBaseVersion.value === null || captionBaseVersion.value === undefined) {
          showToast('Brak wersji captionu — zamknij i otwórz kartę ponownie przed edycją.');
          throw new Error('missing caption base version');
        }
        const body = { ...payload, base_caption_version: captionBaseVersion.value };
        const res = await apiFetch(`/api/posts/${postId}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data = await res.clone().json().catch(() => null);
        if (res.ok && data && typeof data.caption_version === 'number') {
          captionBaseVersion.value = data.caption_version;
          if (activeKanbanCard.value?.post?.id === postId) {
            activeKanbanCard.value.post.caption_version = data.caption_version;
          }
          captionConflict.value = null;
        } else if (res.status === 409) {
          handleCaptionConflict(postId, data, payload, conflictSource);
        }
        return res;
      });
      captionWriteChain = run.catch(() => {});
      return run;
    };

    const handleCaptionConflict = (postId, responseData, attemptedPayload, conflictSource = 'editor') => {
      const detail = responseData && typeof responseData.detail === 'object' ? responseData.detail : null;
      if (!detail || !['caption_version_conflict', 'caption_base_version_required'].includes(detail.code)) {
        return false;
      }
      clearTimeout(captionSaveTimer);
      clearTimeout(threadsSaveTimer);
      const attemptedCaption = attemptedPayload && typeof attemptedPayload.caption === 'string'
        ? attemptedPayload.caption
        : null;
      const attemptedThreadsCaption = attemptedPayload && typeof attemptedPayload.threads_caption === 'string'
        ? attemptedPayload.threads_caption
        : null;
      captionConflict.value = {
        postId,
        attemptedPayload: attemptedPayload ? { ...attemptedPayload } : null,
        source: conflictSource,
        remoteVersion: detail.current_caption_version,
        remoteCaption: detail.current_generated_caption || detail.current_caption || '',
        remoteThreadsCaption: detail.current_threads_caption || '',
        remoteFirstComment: detail.current_first_comment || '',
        localCaption: activeCaption.value,
        attemptedCaption,
        // Plan 059: a manual/sanitize/signature edit of the Threads variant
        // carries only `threads_caption`. The conflict panel compares the
        // Threads variant instead of the IG caption for these writes.
        attemptedThreadsCaption,
        threadsOnly: attemptedThreadsCaption !== null && attemptedCaption === null,
        localThreadsCaption: threadsCaption.value,
      };
      return true;
    };

    const captionConflictBlocksWrite = (notify = false) => {
      if (!captionConflict.value) return false;
      if (notify) showToast('Najpierw rozwiąż konflikt edycji captionu.');
      return true;
    };

    const fetchCopyEngineStatus = async () => {
      try {
        const res = await apiFetch('/api/copy/engine-status');
        copyEngineStatus.value = await res.json();
        // Sync selector to whatever the server has pinned (survives hot-reload)
        selectedProvider.value = copyEngineStatus.value?.forced_provider || '';
      } catch (_) {}
    };

    const setProvider = async (providerKey) => {
      try {
        const res = await apiFetch('/api/copy/provider', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ provider: providerKey || null }),
        });
        const data = await res.json();
        if (res.ok) {
          selectedProvider.value = data.forced_provider || '';
          // Update the status badge directly from the PUT response — it already
          // contains the freshly resolved engine, no need to re-run health probes.
          if (copyEngineStatus.value) {
            copyEngineStatus.value = {
              ...copyEngineStatus.value,
              engine: data.engine,
              forced_provider: data.forced_provider,
            };
          }
        }
      } catch (err) {
        console.error('setProvider error:', err);
      }
    };

    // Providers available for the selector: only those currently healthy + auto option
    const availableProviders = computed(() => {
      const rows = llmRows.value || [];
      const opts = [{ key: '', label: '⚡ Auto (łańcuch priorytetów)' }];
      for (const r of rows) {
        if (r.ok) {
          opts.push({ key: r.key, label: r.label });
        }
      }
      return opts;
    });

    const hookLabels = {
      situational: 'Sytuacyjny (Napięcie Solo)',
      dilemma: 'Błąd / Dylemat Taktyczny',
      mechanic: 'Mechanika & Satysfakcja',
      community: 'Pytanie do Graczy Solo',
    };

    // Content angle (ToneStyle) — was contract-only, now wired through the API.
    const selectedTone = ref('authentic_player');
    const toneLabels = {
      authentic_player: 'Autentyczny gracz (relacja z partii)',
      tactical_deep_dive: 'Taktyczny deep-dive (analiza decyzji)',
      dramatic_story: 'Narracja z napięciem (storytelling)',
      honest_critique: 'Uczciwa krytyka (co zgrzyta)',
    };

    const notesWordCount = computed(() => {
      if (!creatorNotes.value) return 0;
      const words = creatorNotes.value.trim().split(/\s+/).filter(w => w.length > 1);
      return words.length;
    });

    const hashtagCountValid = computed(() => {
      return activeHashtagCount.value >= 3 && activeHashtagCount.value <= 5;
    });

    const onCopyGameChange = async () => {
      selectedGameId.value = copySelectedGameId.value;
      // Picking a shelf game clears any external BGG reference
      copyGameRef.value = null;
      if (activeKanbanCard.value) {
        const matchingGame = games.value.find(g => g.id === copySelectedGameId.value);
        activeKanbanCard.value.board_game = matchingGame || null;
        activeKanbanCard.value.board_game_id = copySelectedGameId.value || null;
        activeKanbanCard.value.game_ref = null;
        try {
          await apiFetch(`/api/kanban/${activeKanbanCard.value.id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ board_game_id: copySelectedGameId.value || null, game_ref: null }),
          });
          await fetchKanban();
        } catch (err) {
          console.error('Error updating card game:', err);
        }
      }
    };

    // ---- BGG search for games outside the collection (game_ref) ----
    const copyGameRef = ref(null);
    const bggSearchQuery = ref('');
    const bggSearchResults = ref([]);
    const bggSearching = ref(false);
    let bggSearchTimer = null;

    const onBggSearchInput = () => {
      clearTimeout(bggSearchTimer);
      const q = bggSearchQuery.value.trim();
      if (q.length < 2) {
        bggSearchResults.value = [];
        return;
      }
      bggSearchTimer = setTimeout(async () => {
        bggSearching.value = true;
        try {
          const res = await apiFetch(`/api/bgg/search?q=${encodeURIComponent(q)}`);
          if (res.ok) {
            const data = await res.json();
            bggSearchResults.value = data.results || [];
          }
        } catch (err) {
          console.error('BGG search failed:', err);
        } finally {
          bggSearching.value = false;
        }
      }, 500);
    };

    const pickBggGame = async (hit) => {
      bggSearchResults.value = [];
      bggSearchQuery.value = hit.name;
      try {
        const res = await apiFetch(`/api/bgg/resolve?bgg_id=${encodeURIComponent(hit.id)}`);
        if (!res.ok) {
          copyGameRef.value = { id: hit.id, name: hit.name };
        } else {
          copyGameRef.value = await res.json();
        }
      } catch (err) {
        console.error('BGG resolve failed:', err);
        copyGameRef.value = { id: hit.id, name: hit.name };
      }
      copySelectedGameId.value = '';
      selectedGameId.value = '';
      if (activeKanbanCard.value) {
        activeKanbanCard.value.board_game_id = null;
        activeKanbanCard.value.board_game = null;
        activeKanbanCard.value.game_ref = JSON.stringify(copyGameRef.value);
        try {
          await apiFetch(`/api/kanban/${activeKanbanCard.value.id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ board_game_id: null, game_ref: activeKanbanCard.value.game_ref }),
          });
        } catch (err) {
          console.error('Error saving game_ref:', err);
        }
      }
    };

    const clearGameRef = async () => {
      copyGameRef.value = null;
      bggSearchQuery.value = '';
      if (activeKanbanCard.value) {
        activeKanbanCard.value.game_ref = null;
        try {
          await apiFetch(`/api/kanban/${activeKanbanCard.value.id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ game_ref: null }),
          });
        } catch (err) {
          console.error('Error clearing game_ref:', err);
        }
      }
    };

    // ---- Content angle (card-level) + VERSUS opponent picker ----
    const contentAngle = ref('');
    const angleLabels = {
      UNBOXING: 'Unboxing / pierwsze wrażenia',
      MID_CAMPAIGN: 'Relacja z kampanii / partii',
      CRITICAL_PERSPECTIVE: 'Krytyczna perspektywa',
      VERSUS: 'Pojedynek (gra vs gra)',
      NEWS_REACTION: 'Reakcja na news',
      CROWDFUNDING_PICK: 'Wybór z crowdfundingu',
    };
    const versusGame = ref(null); // BoardGame snapshot dict (any BGG game)
    const versusQuery = ref('');
    const versusResults = ref([]);
    const versusSearching = ref(false);
    let versusSearchTimer = null;

    const saveCardAngle = async (angle, angleRef) => {
      if (!activeKanbanCard.value) return;
      activeKanbanCard.value.content_angle = angle || null;
      activeKanbanCard.value.angle_ref = angleRef || null;
      try {
        await apiFetch(`/api/kanban/${activeKanbanCard.value.id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content_angle: angle || null, angle_ref: angleRef || null }),
        });
      } catch (err) {
        console.error('Error saving content_angle:', err);
      }
    };

    const onContentAngleChange = async () => {
      if (contentAngle.value !== 'VERSUS') {
        versusGame.value = null;
        versusQuery.value = '';
        versusResults.value = [];
        await saveCardAngle(contentAngle.value, null);
      } else {
        await saveCardAngle(
          contentAngle.value,
          versusGame.value ? `bgg:${versusGame.value.id}` : null,
        );
      }
    };

    const onVersusSearchInput = () => {
      clearTimeout(versusSearchTimer);
      const q = versusQuery.value.trim();
      if (q.length < 2) {
        versusResults.value = [];
        return;
      }
      versusSearchTimer = setTimeout(async () => {
        versusSearching.value = true;
        try {
          const res = await apiFetch(`/api/bgg/search?q=${encodeURIComponent(q)}`);
          if (res.ok) {
            const data = await res.json();
            versusResults.value = data.results || [];
          }
        } catch (err) {
          console.error('BGG versus search failed:', err);
        } finally {
          versusSearching.value = false;
        }
      }, 500);
    };

    const pickVersusGame = async (hit) => {
      versusResults.value = [];
      versusQuery.value = hit.name;
      try {
        const res = await apiFetch(`/api/bgg/resolve?bgg_id=${encodeURIComponent(hit.id)}`);
        versusGame.value = res.ok ? await res.json() : { id: hit.id, name: hit.name };
      } catch (err) {
        console.error('BGG resolve failed:', err);
        versusGame.value = { id: hit.id, name: hit.name };
      }
      await saveCardAngle('VERSUS', `bgg:${versusGame.value.id}`);
    };

    const clearVersusGame = async () => {
      versusGame.value = null;
      versusQuery.value = '';
      versusResults.value = [];
      await saveCardAngle(contentAngle.value, null);
    };

    let notesSaveTimer = null;
    const onNotesInput = () => {
      clearTimeout(notesSaveTimer);
      notesSaveTimer = setTimeout(() => {
        saveNotesToActiveCard();
      }, 400);
    };

    const saveNotesToActiveCard = async () => {
      const postId = await getActivePostId();
      if (postId) {
        try {
          const res = await apiFetch(`/api/posts/${postId}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              draft_notes: creatorNotes.value,
            }),
          });
          if (!res.ok) {
            validationMessage.value = await readApiErrorDetail(res, 'Nie udało się zapisać notatek');
            return;
          }
          if (activeKanbanCard.value && activeKanbanCard.value.post) {
            activeKanbanCard.value.post.draft_notes = creatorNotes.value;
          }
        } catch (err) {
          console.error('Error auto-saving notes:', err);
          validationMessage.value = 'Nie udało się zapisać notatek — sprawdź połączenie.';
        }
      }
    };

    let captionSaveTimer = null;
    const onCaptionInput = () => {
      // A manual edit supersedes a staged proposal — the preview must never
      // show text that is no longer what the operator is editing.
      if (pendingCaptionProposal.value) pendingCaptionProposal.value = null;
      const tags = (activeCaption.value.match(/#[a-zA-Z0-9_ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+/g) || []);
      activeHashtagCount.value = tags.length;
      // Manual editing invalidates the one-step undo — the text state no
      // longer matches what apply wrote.
      captionUndoSnapshot.value = null;
      clearTimeout(captionSaveTimer);
      if (captionConflict.value) return;
      captionSaveTimer = setTimeout(() => {
        saveCaptionToActiveCard();
      }, 500);
    };

    const saveCaptionToActiveCard = async () => {
      if (captionConflictBlocksWrite(false)) return;
      const postId = await getActivePostId();
      if (postId) {
        try {
          const res = await enqueueCaptionWrite(postId, {
            caption: activeCaption.value,
            generated_caption: activeCaption.value,
          });
          if (res.ok && activeKanbanCard.value && activeKanbanCard.value.post) {
            activeKanbanCard.value.post.caption = activeCaption.value;
            activeKanbanCard.value.post.generated_caption = activeCaption.value;
          }
        } catch (err) {
          console.error('Error auto-saving caption:', err);
        }
      }
    };

    // Plan 059: manual Threads variant editing mirrors the caption autosave —
    // 500 ms debounce, paused while a conflict is unresolved, written through
    // the same optimistic-lock FIFO (base_caption_version + 409 conflict panel).
    let threadsSaveTimer = null;
    const onThreadsInput = () => {
      // Manual editing invalidates the one-step apply undo snapshot.
      captionUndoSnapshot.value = null;
      clearTimeout(threadsSaveTimer);
      if (captionConflict.value) return;
      threadsSaveTimer = setTimeout(() => {
        saveThreadsToActiveCard();
      }, 500);
    };

    const saveThreadsToActiveCard = async () => {
      if (captionConflictBlocksWrite(false)) return;
      const postId = await getActivePostId();
      if (!postId) return;
      try {
        const res = await enqueueCaptionWrite(postId, {
          threads_caption: threadsCaption.value || null,
        });
        if (res.ok && activeKanbanCard.value && activeKanbanCard.value.post) {
          activeKanbanCard.value.post.threads_caption = threadsCaption.value || null;
        }
      } catch (err) {
        console.error('Error auto-saving threads variant:', err);
      }
    };

    const saveFirstComment = async () => {
      if (captionConflictBlocksWrite(false)) return;
      const postId = await getActivePostId();
      if (postId) {
        try {
          const res = await enqueueCaptionWrite(postId, { first_comment: firstComment.value || null }, 'payload');
          if (res.ok && activeKanbanCard.value && activeKanbanCard.value.post) {
            activeKanbanCard.value.post.first_comment = firstComment.value || null;
          }
        } catch (err) {
          console.error('Error saving first comment:', err);
        }
      }
    };

    const sanitizeCaption = async () => {
      if (captionConflictBlocksWrite(true)) return;
      clearTimeout(threadsSaveTimer);
      const pairs = [
        [activeCaption, 'caption'],
        [threadsCaption, 'threads_caption'],
        [firstComment, 'first_comment'],
      ];
      let changedAny = false;
      try {
        for (const [target, field] of pairs) {
          const text = target.value;
          if (!text) continue;
          const res = await apiFetch('/api/copy/sanitize', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text }),
          });
          const data = await res.json();
          if (data.changed) {
            target.value = data.cleaned;
            changedAny = true;
            // Sanitizing is a manual edit — invalidate the apply undo snapshot.
            captionUndoSnapshot.value = null;
            const postId = await getActivePostId();
            if (postId) {
              const writeRes = await enqueueCaptionWrite(postId, { [field]: data.cleaned, ...(field === 'caption' ? { generated_caption: data.cleaned } : {}) }, 'payload');
              if (writeRes.status === 409) break;
            }
          }
        }
        if (!captionConflict.value) {
          showToast(changedAny
            ? 'Wyczyszczono artefakty AI (długie myślniki, cudzysłowy, markdown)'
            : 'Tekst jest już czysty — brak artefaktów AI');
        }
        if (!captionConflict.value && activeKanbanCard.value && activeKanbanCard.value.post) {
          activeKanbanCard.value.post.caption = activeCaption.value;
          activeKanbanCard.value.post.generated_caption = activeCaption.value;
          activeKanbanCard.value.post.threads_caption = threadsCaption.value;
          activeKanbanCard.value.post.first_comment = firstComment.value;
        }
      } catch (err) {
        console.error('Sanitize error:', err);
        showToast('Błąd czyszczenia tekstu');
      }
    };

    const generateHooks = async () => {
      if (notesWordCount.value < 5) return;
      isGeneratingHooks.value = true;
      validationMessage.value = '';
      hookDiversityWarnings.value = [];
      maxHookSimilarity.value = 0;
      startGenerationPhase('hooks');
      // Save draft notes
      await saveNotesToActiveCard();
      try {
        const postId = await getActivePostId();
        const res = await apiFetch('/api/copy/hooks', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            notes: creatorNotes.value,
            game_id: copySelectedGameId.value || null,
            game_ref: copyGameRef.value,
            content_angle: contentAngle.value || null,
            versus_game_ref: versusGame.value,
            post_id: postId,
          }),
        });
        if (!res.ok) {
          const detail = await readApiErrorDetail(res, 'Błąd generowania hooków');
          validationMessage.value = detail;
          showToast(detail);
          return;
        }
        const data = await res.json();
        generatedHooks.value = data.hooks;
        hookDiversityWarnings.value = Array.isArray(data.diversity_warnings) ? data.diversity_warnings : [];
        maxHookSimilarity.value = Number(data.max_hook_similarity) || 0;
        if (data.engine) {
          copyEngineStatus.value = { ...copyEngineStatus.value, engine: data.engine };
        }
        if (data.degraded) {
          showToast(data.generation_error || 'LLM niedostępny — użyto szablonu, quota zwrócona');
        }
        // Hooks are proposals only — a stale staged caption from an earlier
        // run no longer matches the current hook set.
        clearPendingCaptionProposal();
      } catch (err) {
        console.error('Error generating hooks:', err);
        showToast('Błąd generowania hooków: ' + (err?.message || 'brak połączenia'));
      } finally {
        stopGenerationPhase();
        isGeneratingHooks.value = false;
        await refreshAuthQuotas();
        fetchAttention();
      }
    };

    // Selecting a hook is free/local — no LLM call, no writes.
    const selectHook = (variantKey) => {
      selectedHookVariant.value = variantKey;
      pendingCaptionProposal.value = null;
    };

    // Tone changes never auto-compose (that would silently spend LLM quota);
    // they only invalidate a pending proposal built with the previous tone.
    const onToneChange = () => {
      pendingCaptionProposal.value = null;
    };

    const composeSelectedCaption = async () => {
      if (!generatedHooks.value || notesWordCount.value < 5) return;
      if (isComposingCaption.value) return;
      isComposingCaption.value = true;
      startGenerationPhase('compose');
      try {
        const res = await apiFetch('/api/copy/compose', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            notes: creatorNotes.value,
            hook_variant: selectedHookVariant.value,
            game_id: copySelectedGameId.value || null,
            game_ref: copyGameRef.value,
            hook_text: generatedHooks.value ? generatedHooks.value[selectedHookVariant.value] : null,
            tone: selectedTone.value,
            with_threads: true,
            content_angle: contentAngle.value || null,
            versus_game_ref: versusGame.value,
            post_id: await getActivePostId(),
          }),
        });
        if (res.ok) {
          const data = await res.json();
          // Staged only — nothing is written to the post until the user
          // explicitly applies the proposal.
          pendingCaptionProposal.value = {
            caption: data.caption,
            threads_caption: data.threads_caption || '',
            hashtag_count: parseInt(data.hashtag_count || '0'),
            hook_type: data.hook_type || selectedHookVariant.value,
            engine: data.engine || null,
            copy_engine: data.copy_engine || data.engine || null,
            persona_version: data.persona_version || null,
            created_at: new Date().toISOString(),
          };
          if (data.engine) {
            copyEngineStatus.value = { ...copyEngineStatus.value, engine: data.engine };
          }
          if (data.degraded) {
            showToast(data.generation_error || 'LLM niedostępny — caption z szablonu, quota zwrócona');
          }
        } else {
          const detail = await readApiErrorDetail(res, 'błąd');
          showToast(`Składanie captiona: ${detail}`);
        }
      } catch (err) {
        console.error('Error composing caption:', err);
        showToast('Błąd składania captiona: ' + (err?.message || 'brak połączenia'));
      } finally {
        stopGenerationPhase();
        isComposingCaption.value = false;
        await refreshAuthQuotas();
        fetchAttention();
      }
    };

    const applyCaptionProposal = async () => {
      if (captionConflictBlocksWrite(true)) return;
      const proposal = pendingCaptionProposal.value;
      if (!proposal) return;
      const postId = await getActivePostId();
      if (!postId) return;
      const post = (activeKanbanCard.value && activeKanbanCard.value.post) || {};
      // Capture the exact pre-apply state so apply is undoable — both the
      // persisted post fields AND what the operator SAW (the visible hook
      // selection), not only what was persisted.
      captionUndoSnapshot.value = {
        caption: post.caption ?? null,
        generated_caption: post.generated_caption ?? null,
        threads_caption: post.threads_caption ?? null,
        hook_type: post.hook_type ?? null,
        persona_version: post.persona_version ?? null,
        copy_engine: post.copy_engine ?? null,
        selected_hook_variant: selectedHookVariant.value ?? null,
      };
      // A stale autosave timer must not fire after the explicit write.
      clearTimeout(captionSaveTimer);
      clearTimeout(threadsSaveTimer);
      try {
        const snapshotPayload = post.generated_caption_snapshot
          ? {}
          : { generated_caption_snapshot: proposal.caption };
        const res = await enqueueCaptionWrite(postId, {
          draft_notes: creatorNotes.value,
          generated_caption: proposal.caption,
          caption: proposal.caption,
          threads_caption: proposal.threads_caption || null,
          hook_type: proposal.hook_type,
          persona_version: proposal.persona_version,
          copy_engine: proposal.copy_engine || proposal.engine || null,
          ...snapshotPayload,
        }, 'payload');
        if (!res.ok) {
          captionUndoSnapshot.value = null;
          if (!(res.status === 409 && captionConflict.value)) {
            showToast('Nie udało się zapisać propozycji w poście');
          }
          return;
        }
        activeCaption.value = proposal.caption;
        threadsCaption.value = proposal.threads_caption || '';
        activeHashtagCount.value = proposal.hashtag_count;
        if (activeKanbanCard.value) {
          if (!activeKanbanCard.value.post) activeKanbanCard.value.post = {};
          activeKanbanCard.value.post.draft_notes = creatorNotes.value;
          activeKanbanCard.value.post.generated_caption = proposal.caption;
          if (!activeKanbanCard.value.post.generated_caption_snapshot) {
            activeKanbanCard.value.post.generated_caption_snapshot = proposal.caption;
          }
          activeKanbanCard.value.post.caption = proposal.caption;
          activeKanbanCard.value.post.threads_caption = proposal.threads_caption || null;
          activeKanbanCard.value.post.hook_type = proposal.hook_type;
          activeKanbanCard.value.post.persona_version = proposal.persona_version;
          activeKanbanCard.value.post.copy_engine = proposal.copy_engine || proposal.engine || null;
          if (activeKanbanCard.value.status === 'ideas') {
            await moveCardDirect(activeKanbanCard.value.id, 'preparing', 0);
          } else {
            await fetchKanban();
          }
        }
        pendingCaptionProposal.value = null;
        showToast('Zastosowano propozycję captiona — zapisano w poście');
      } catch (err) {
        captionUndoSnapshot.value = null;
        console.error('Error applying caption proposal:', err);
        showToast('Błąd zastosowania propozycji');
      }
    };

    const undoCaptionApply = async () => {
      if (captionConflictBlocksWrite(true)) return;
      const snapshot = captionUndoSnapshot.value;
      if (!snapshot) return;
      const postId = await getActivePostId();
      if (!postId) return;
      clearTimeout(captionSaveTimer);
      clearTimeout(threadsSaveTimer);
      try {
        const res = await enqueueCaptionWrite(postId, {
          caption: snapshot.caption,
          generated_caption: snapshot.generated_caption,
          threads_caption: snapshot.threads_caption,
          hook_type: snapshot.hook_type,
          persona_version: snapshot.persona_version,
          copy_engine: snapshot.copy_engine,
        }, 'payload');
        if (!res.ok) {
          if (!(res.status === 409 && captionConflict.value)) {
            showToast('Nie udało się cofnąć zastosowania');
          }
          return;
        }
        activeCaption.value = snapshot.generated_caption || snapshot.caption || '';
        threadsCaption.value = snapshot.threads_caption || '';
        const tags = (activeCaption.value.match(/#[a-zA-Z0-9_ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+/g) || []);
        activeHashtagCount.value = tags.length;
        // Restore the operator-visible selection first (what they saw before
        // apply); fall back to the persisted hook_type for older snapshots.
        // The backend write payload above is unchanged — this is UI-state only.
        if (snapshot.selected_hook_variant) {
          selectedHookVariant.value = snapshot.selected_hook_variant;
        } else if (snapshot.hook_type) {
          selectedHookVariant.value = snapshot.hook_type;
        }
        if (activeKanbanCard.value && activeKanbanCard.value.post) {
          activeKanbanCard.value.post.caption = snapshot.caption;
          activeKanbanCard.value.post.generated_caption = snapshot.generated_caption;
          activeKanbanCard.value.post.threads_caption = snapshot.threads_caption;
          activeKanbanCard.value.post.hook_type = snapshot.hook_type;
          activeKanbanCard.value.post.persona_version = snapshot.persona_version;
          activeKanbanCard.value.post.copy_engine = snapshot.copy_engine;
        }
        captionUndoSnapshot.value = null;
        showToast('Cofnięto zastosowanie propozycji');
      } catch (err) {
        console.error('Error undoing caption apply:', err);
        showToast('Błąd cofania zastosowania');
      }
    };

    const copyCaptionToClipboard = () => {
      if (!activeCaption.value) return;
      copyText(activeCaption.value);
    };

    const copyText = (text) => {
      navigator.clipboard.writeText(text).then(() => {
        showToast('Skopiowano treść do schowka!');
      }).catch(() => {
        showToast('Nie udało się skopiować automatycznie.');
      });
    };

    const resolveCaptionConflictUseServer = async () => {
      const conflict = captionConflict.value;
      if (!conflict) return;
      captionBaseVersion.value = typeof conflict.remoteVersion === 'number' ? conflict.remoteVersion : null;
      activeCaption.value = conflict.remoteCaption || '';
      threadsCaption.value = conflict.remoteThreadsCaption || '';
      firstComment.value = conflict.remoteFirstComment || '';
      const tags = (activeCaption.value.match(/#[a-zA-Z0-9_ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+/g) || []);
      activeHashtagCount.value = tags.length;
      if (activeKanbanCard.value?.post?.id === conflict.postId) {
        activeKanbanCard.value.post.caption = conflict.remoteCaption || null;
        activeKanbanCard.value.post.generated_caption = conflict.remoteCaption || null;
        activeKanbanCard.value.post.threads_caption = conflict.remoteThreadsCaption || null;
        activeKanbanCard.value.post.first_comment = conflict.remoteFirstComment || null;
        activeKanbanCard.value.post.caption_version = conflict.remoteVersion;
      }
      captionConflict.value = null;
      clearTimeout(captionSaveTimer);
      clearTimeout(threadsSaveTimer);
      await fetchKanban();
      showToast('Wczytano wersję z serwera.');
    };

    const resolveCaptionConflictKeepMine = async () => {
      const conflict = captionConflict.value;
      if (!conflict) return;
      captionBaseVersion.value = typeof conflict.remoteVersion === 'number' ? conflict.remoteVersion : null;
      captionConflict.value = null;
      clearTimeout(captionSaveTimer);
      clearTimeout(threadsSaveTimer);
      if (conflict.source === 'payload' && conflict.attemptedPayload) {
        await enqueueCaptionWrite(conflict.postId, { ...conflict.attemptedPayload }, 'payload');
      } else if (conflict.threadsOnly) {
        // Plan 059: the conflicting write was a manual Threads edit — retry the
        // Threads variant, not the IG caption.
        await saveThreadsToActiveCard();
      } else {
        await saveCaptionToActiveCard();
      }
      if (!captionConflict.value) {
        showToast('Ponowiono zapis twojej wersji.');
      }
    };

    const copyCaptionConflictMine = () => {
      const conflict = captionConflict.value;
      if (!conflict) return;
      if (conflict.threadsOnly) {
        // Plan 059: threads-only conflict — copy the attempted/current Threads
        // variant instead of the IG caption.
        const attemptedThreads = conflict.attemptedThreadsCaption;
        const localThreads = threadsCaption.value || conflict.localThreadsCaption || '';
        let threadsText = attemptedThreads || localThreads;
        if (attemptedThreads && localThreads && attemptedThreads !== localThreads) {
          threadsText = `PRÓBA ZAPISU (Threads):\n${attemptedThreads}\n\nAKTUALNY EDYTOR (Threads):\n${localThreads}`;
        }
        if (threadsText) copyText(threadsText);
        return;
      }
      const attempted = conflict.attemptedCaption;
      const local = activeCaption.value || conflict.localCaption || '';
      let text = attempted || local;
      if (attempted && local && attempted !== local) {
        text = `PRÓBA ZAPISU:\n${attempted}\n\nAKTUALNY EDYTOR:\n${local}`;
      }
      if (text) copyText(text);
    };

    const renderedMockupUrl = ref(null);
    const isGeneratingMockup = ref(false);

    const generateMockupPng = async () => {
      if (!activeCaption.value) return;
      isGeneratingMockup.value = true;
      try {
        const res = await apiFetch('/api/copy/render-mockup', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            caption: activeCaption.value,
            game_id: copySelectedGameId.value || null,
            image_path: uploadedImagePath.value || null,
          }),
        });
        if (res.ok) {
          const data = await res.json();
          renderedMockupUrl.value = data.mockup_url;
          showToast('Wygenerowano makietę posta Instagram (PNG)!');
        } else {
          showToast('Błąd generowania makiety');
        }
      } catch (err) {
        console.error('Error generating mockup:', err);
        showToast('Błąd połączenia z serwerem');
      } finally {
        isGeneratingMockup.value = false;
      }
    };

    // ----------------------------------------------------
    // POST APPROVAL & EXPORT (Unified Pipeline Actions)
    // ----------------------------------------------------
    const approveCard = async (card) => {
      if (!card) return;
      let postId = card.post ? card.post.id : null;
      if (!postId && card.id) {
        try {
          const pRes = await apiFetch(`/api/posts/by-card/${card.id}`);
          if (pRes.ok) {
            const pData = await pRes.json();
            card.post = pData;
            postId = pData.id;
          }
        } catch (_) {}
      }
      if (!postId) return;
      try {
        const res = await apiFetch(`/api/posts/${postId}/approve`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ is_approved: true }),
        });
        if (res.ok) {
          showToast('Post zatwierdzony! Karta w kolumnie "Zatwierdzone".');
          await fetchKanban();
        }
      } catch (err) {
        console.error('Error approving post:', err);
        showToast('Błąd podczas zatwierdzania posta');
      }
    };

    const approveActiveCard = async () => {
      if (activeKanbanCard.value) {
        await approveCard(activeKanbanCard.value);
      }
    };

    const exportCard = async (card) => {
      if (!card) return;
      let postId = card.post ? card.post.id : null;
      if (!postId && card.id) {
        try {
          const pRes = await apiFetch(`/api/posts/by-card/${card.id}`);
          if (pRes.ok) {
            const pData = await pRes.json();
            card.post = pData;
            postId = pData.id;
          }
        } catch (_) {}
      }
      if (!postId) return;
      try {
        const res = await apiFetch('/api/export/post', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            post_id: postId,
          }),
        });
        if (res.ok) {
          showToast('Wygenerowano pakiet publikacyjny w exports/! Karta przeniesiona do Zaplanowanych.');
          activeTab.value = 'export';
          await fetchExports();
          await fetchKanban();
        } else {
          const err = await res.json();
          showToast(`Błąd eksportu: ${err.detail || 'Nieznany błąd'}`);
        }
      } catch (err) {
        console.error('Export error:', err);
        showToast('Błąd podczas eksportu posta');
      }
    };

    const exportActiveCard = async () => {
      if (activeKanbanCard.value) {
        await exportCard(activeKanbanCard.value);
      }
    };

    // ----------------------------------------------------
    // TAB 4: MOJA PÓŁKA & BGG RADAR
    // ----------------------------------------------------
    const games = ref([]);
    const searchQuery = ref('');
    const bggUsername = ref('');
    const isSyncingBgg = ref(false);
    const hotnessList = ref([]);
    const hotnessMeta = ref(null);
    const hotnessSourceLabel = computed(() => {
      if (!hotnessMeta.value) return '';
      const source = hotnessMeta.value.source;
      const original = hotnessMeta.value.original_source;
      if (source === 'live') return 'LIVE BGG';
      if (source === 'cache') return original === 'fallback' ? 'CACHE · fallback' : 'CACHE · live';
      if (source === 'fallback') return 'OFFLINE FALLBACK';
      return 'ŹRÓDŁO NIEZNANE';
    });
    const hotnessIsFallback = computed(() => {
      if (!hotnessMeta.value) return false;
      return hotnessMeta.value.source === 'fallback' || hotnessMeta.value.original_source === 'fallback';
    });
    const publishers = ref([]);

    const fetchGames = async () => {
      try {
        const q = searchQuery.value ? `?query=${encodeURIComponent(searchQuery.value)}` : '';
        const res = await apiFetch(`/api/collection${q}`);
        const data = await res.json();
        games.value = data.games || [];
      } catch (err) {
        console.error('Error fetching collection:', err);
      }
    };

    // Shelf DOM cap (Plan 024): rendering ~200 games at once produces hundreds
    // of interactive nodes; show 48 by default, all when searching.
    const shelfDisplayLimit = ref(48);
    // Client-side shelf filters + sorting (Plan 048). 0 = filter inactive.
    const shelfSort = ref('name');
    const shelfFilterPlayers = ref(0);
    const shelfFilterMaxTime = ref(0);
    const shelfFilterMinRating = ref(0);
    const shelfFiltersActive = computed(() =>
      shelfSort.value !== 'name' ||
      shelfFilterPlayers.value > 0 ||
      shelfFilterMaxTime.value > 0 ||
      shelfFilterMinRating.value > 0
    );
    const clearShelfFilters = () => {
      shelfSort.value = 'name';
      shelfFilterPlayers.value = 0;
      shelfFilterMaxTime.value = 0;
      shelfFilterMinRating.value = 0;
    };
    const visibleGames = computed(() => {
      let list = games.value.slice();
      // Active filters: missing metadata never matches an active filter.
      if (shelfFilterPlayers.value > 0) {
        const n = shelfFilterPlayers.value;
        list = list.filter((g) =>
          g.min_players && g.max_players && g.min_players <= n && n <= g.max_players
        );
      }
      if (shelfFilterMaxTime.value > 0) {
        const t = shelfFilterMaxTime.value;
        list = list.filter((g) => g.playing_time && g.playing_time <= t);
      }
      if (shelfFilterMinRating.value > 0) {
        const r = shelfFilterMinRating.value;
        list = list.filter((g) => g.rating_avg && g.rating_avg >= r);
      }
      // Sorting: missing values always go last.
      const missingLast = (v) => (v === null || v === undefined || v === 0 || v === '');
      if (shelfSort.value === 'rating') {
        list.sort((a, b) => {
          if (missingLast(a.rating_avg)) return 1;
          if (missingLast(b.rating_avg)) return -1;
          return b.rating_avg - a.rating_avg;
        });
      } else if (shelfSort.value === 'time') {
        list.sort((a, b) => {
          if (missingLast(a.playing_time)) return 1;
          if (missingLast(b.playing_time)) return -1;
          return a.playing_time - b.playing_time;
        });
      } else if (shelfSort.value === 'players') {
        list.sort((a, b) => {
          if (missingLast(a.max_players)) return 1;
          if (missingLast(b.max_players)) return -1;
          return a.max_players - b.max_players;
        });
      } else {
        list.sort((a, b) => (a.name || '').localeCompare(b.name || '', 'pl'));
      }
      if (searchQuery.value.trim() || shelfFiltersActive.value) return list;
      return list.slice(0, shelfDisplayLimit.value);
    });
    const showMoreGames = () => {
      shelfDisplayLimit.value += 48;
    };
    watch(searchQuery, () => {
      shelfDisplayLimit.value = 48;
    });

    let searchTimer = null;
    const debouncedSearch = () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        fetchGames();
      }, 300);
    };

    const fetchHotness = async () => {
      try {
        const res = await apiFetch('/api/radar/hotness');
        const data = await res.json();
        hotnessList.value = data.hotness || [];
        hotnessMeta.value = data.meta || null;
      } catch (err) {
        console.error('Error fetching hotness:', err);
      }
    };

    const forumThreads = ref([]);
    const isFetchingForum = ref(false);
    const forumFilterSolo = ref(false);
    const forumFilterGame = ref('');
    const forumCategory = ref('');

    const setForumCategory = (cat) => {
      forumCategory.value = cat;
      fetchForumThreads(false);
    };
    
    const forumHasFilters = computed(() => !!(forumCategory.value || forumFilterGame.value || forumFilterSolo.value));
    const clearForumFilters = () => {
      forumCategory.value = '';
      forumFilterGame.value = '';
      forumFilterSolo.value = false;
      fetchForumThreads(false);
    };

    const fetchForumThreads = async (refresh = false) => {
      isFetchingForum.value = true;
      try {
        let url = '/api/forum/threads?';
        if (forumCategory.value) url += `category=${encodeURIComponent(forumCategory.value)}&`;
        else if (forumFilterSolo.value) url += 'solo=1&';
        if (forumFilterGame.value) url += `game=${encodeURIComponent(forumFilterGame.value)}&`;
        if (refresh) url += 'refresh=1&';
        const res = await apiFetch(url);
        forumThreads.value = await res.json();
      } catch (err) {
        console.error('Error fetching forum threads:', err);
      } finally {
        isFetchingForum.value = false;
      }
    };

    const synthesizeThread = async (thread) => {
      showToast(`Uruchamiam syntezę AI dla wątku: ${thread.title}...`);
      try {
        const res = await apiFetch('/api/forum/synthesize-thread', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            thread_id: thread.thread_id,
            title: thread.title,
            snippet: thread.summary_snippet || ''
          })
        });
        const data = await res.json();
        
        // Zrób kartę na podstawie syntezy
        const cardRes = await apiFetch('/api/kanban', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            title: thread.title,
            status: 'ideas',
            draft_notes: data.starter_notes,
            content_angle: data.content_angle || 'CRITICAL_PERSPECTIVE',
          })
        });
        if (cardRes.ok) {
          showToast('Karta utworzona! Sprawdź Kanban.');
          await fetchKanban();
        } else {
          showToast('Błąd przy tworzeniu karty.');
        }
      } catch (err) {
        console.error('Błąd syntezy AI:', err);
        showToast('Błąd połączenia z modułem syntezy AI.');
      } finally {
        await refreshAuthQuotas();
      }
    };

    const fetchPublishers = async () => {
      try {
        const suffix = isAgent.value ? '?verified_only=1' : '';
        const res = await apiFetch(`/api/publishers${suffix}`);
        const data = await res.json();
        publishers.value = data.publishers || [];
      } catch (err) {
        console.error('Error fetching publishers:', err);
      }
    };

    const publisherFilter = ref('');
    const filteredPublishers = computed(() => {
      const q = publisherFilter.value.trim().toLowerCase();
      if (!q) return publishers.value;
      return publishers.value.filter((pub) =>
        (pub.bgg_publisher_name || '').toLowerCase().includes(q) ||
        (pub.ig_handle || '').toLowerCase().includes(q) ||
        (pub.threads_handle || '').toLowerCase().includes(q)
      );
    });
    const hasDistinctThreadsHandle = (pub) => {
      const ig = (pub?.ig_handle || '').trim().toLowerCase();
      const th = (pub?.threads_handle || '').trim().toLowerCase();
      return !!th && th !== ig;
    };

    const verifyPub = async (pubId) => {
      try {
        await apiFetch(`/api/publishers/${pubId}/verify`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ is_verified: true }),
        });
        showToast('Wydawca zweryfikowany na stałe');
        await fetchPublishers();
      } catch (err) {
        console.error('Error verifying publisher:', err);
      }
    };

    const newPubName = ref('');
    const newPubHandle = ref('');
    const newPubThreadsHandle = ref('');
    const editingPubId = ref(null);
    const editPubName = ref('');
    const editPubHandle = ref('');
    const editPubThreadsHandle = ref('');
    const editPubVerified = ref(false);

    const normalizeHandle = (h) => {
      const clean = (h || '').trim().replace(/^@+/, '');
      return clean ? '@' + clean : '';
    };

    const addPublisher = async () => {
      try {
        const res = await apiFetch('/api/publishers', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            bgg_publisher_name: newPubName.value.trim(),
            ig_handle: normalizeHandle(newPubHandle.value),
            threads_handle: normalizeHandle(newPubThreadsHandle.value) || null,
            is_verified: true, // manually entered = human-confirmed
            notes: 'Dodany ręcznie z zakładki Wydawcy',
          }),
        });
        if (!res.ok) throw new Error('save failed');
        newPubName.value = '';
        newPubHandle.value = '';
        newPubThreadsHandle.value = '';
        showToast('Dodano wydawcę (ręczny wpis = zweryfikowany)');
        await fetchPublishers();
      } catch (err) {
        showToast('Błąd dodawania wydawcy');
        console.error('Error adding publisher:', err);
      }
    };

    const startEditPub = (pub) => {
      editingPubId.value = pub.id;
      editPubName.value = pub.bgg_publisher_name;
      editPubHandle.value = pub.ig_handle;
      editPubThreadsHandle.value = pub.threads_handle || '';
      editPubVerified.value = !!pub.is_verified;
    };

    const savePubEdit = async (pubId) => {
      try {
        const res = await apiFetch(`/api/publishers/${pubId}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            bgg_publisher_name: editPubName.value.trim(),
            ig_handle: normalizeHandle(editPubHandle.value),
            threads_handle: normalizeHandle(editPubThreadsHandle.value) || null,
            is_verified: editPubVerified.value,
          }),
        });
        if (!res.ok) throw new Error('save failed');
        editingPubId.value = null;
        showToast('Zaktualizowano wydawcę');
        await fetchPublishers();
      } catch (err) {
        showToast('Błąd zapisu wydawcy');
        console.error('Error updating publisher:', err);
      }
    };

    const deletePub = async (pub) => {
      if (!confirm(`Usunąć mapowanie "${pub.bgg_publisher_name}" (${pub.ig_handle})?`)) return;
      try {
        await apiFetch(`/api/publishers/${pub.id}`, { method: 'DELETE' });
        showToast('Usunięto wydawcę');
        await fetchPublishers();
      } catch (err) {
        console.error('Error deleting publisher:', err);
      }
    };

    // ----------------------------------------------------
    // CONTENT SIGNATURES (reusable caption / first-comment / Threads blocks)
    // ----------------------------------------------------
    const signatures = ref([]);
    const newSigName = ref('');
    const newSigKind = ref('caption');
    const newSigContent = ref('');
    const editingSigId = ref(null);
    const editSig = ref({ name: '', content: '', kind: 'caption' });

    const fetchSignatures = async () => {
      try {
        const res = await apiFetch('/api/signatures');
        const data = await res.json();
        signatures.value = data.signatures || [];
      } catch (err) {
        console.error('Error fetching signatures:', err);
      }
    };

    const addSignature = async () => {
      try {
        const res = await apiFetch('/api/signatures', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            name: newSigName.value.trim(),
            content: newSigContent.value.trim(),
            kind: newSigKind.value,
            is_default: signatures.value.filter((sig) => sig.kind === newSigKind.value).length === 0,
          }),
        });
        if (!res.ok) throw new Error('save failed');
        newSigName.value = '';
        newSigContent.value = '';
        showToast('Dodano sygnaturę');
        await fetchSignatures();
      } catch (err) {
        showToast('Błąd dodawania sygnatury');
        console.error('Error adding signature:', err);
      }
    };

    const startEditSig = (sig) => {
      editingSigId.value = sig.id;
      editSig.value = { name: sig.name, content: sig.content, kind: sig.kind };
    };

    const saveSigEdit = async (sigId) => {
      try {
        const res = await apiFetch(`/api/signatures/${sigId}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(editSig.value),
        });
        if (!res.ok) throw new Error('save failed');
        editingSigId.value = null;
        showToast('Zaktualizowano sygnaturę');
        await fetchSignatures();
      } catch (err) {
        showToast('Błąd zapisu sygnatury');
        console.error('Error updating signature:', err);
      }
    };

    const deleteSig = async (sig) => {
      if (!confirm(`Usunąć sygnaturę "${sig.name}"?`)) return;
      try {
        await apiFetch(`/api/signatures/${sig.id}`, { method: 'DELETE' });
        showToast('Usunięto sygnaturę');
        await fetchSignatures();
      } catch (err) {
        console.error('Error deleting signature:', err);
      }
    };

    const setSigDefault = async (sig) => {
      try {
        await apiFetch(`/api/signatures/${sig.id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ is_default: true }),
        });
        showToast('Ustawiono domyślną sygnaturę');
        await fetchSignatures();
      } catch (err) {
        console.error('Error setting default signature:', err);
      }
    };

    const insertSignature = async (sig) => {
      const content = (sig.content || '').trim();
      if (!content) return;
      if (!activeKanbanCard.value) {
        showToast('Najpierw wybierz aktywny projekt, do którego wstawić sygnaturę.');
        return;
      }
      if (captionConflictBlocksWrite(true)) return;
      if (sig.kind === 'first_comment') {
        firstComment.value = firstComment.value.trim() ? `${firstComment.value.trim()}\n\n${content}` : content;
        await saveFirstComment();
        showToast('Wstawiono sygnaturę do pierwszego komentarza');
        return;
      }
      const target = sig.kind === 'threads' ? threadsCaption : activeCaption;
      target.value = target.value.trim() ? `${target.value.trim()}\n\n${content}` : content;
      const postId = await getActivePostId();
      if (postId) {
        const body = sig.kind === 'threads'
          ? { threads_caption: threadsCaption.value }
          : { caption: activeCaption.value, generated_caption: activeCaption.value };
        const res = await enqueueCaptionWrite(postId, body, 'payload');
        if (res.ok && activeKanbanCard.value.post) {
          if (sig.kind === 'threads') {
            activeKanbanCard.value.post.threads_caption = threadsCaption.value;
          } else {
            activeKanbanCard.value.post.caption = activeCaption.value;
            activeKanbanCard.value.post.generated_caption = activeCaption.value;
          }
        }
      }
      if (!captionConflict.value) {
        showToast('Wstawiono sygnaturę do aktywnej treści');
      }
    };

    // ----------------------------------------------------
    // PROACTIVE RADAR (tygodniowe propozycje -> kolumna Pomysły)
    // ----------------------------------------------------
    const radarReport = ref(null);
    const isLoadingRadar = ref(false);
    const isPopulatingIdeas = ref(false);
    const populatedIdeaIds = ref([]);

    const fetchRadarProposals = async () => {
      isLoadingRadar.value = true;
      try {
        const res = await apiFetch('/api/radar/proposals');
        if (res.ok) {
          radarReport.value = await res.json();
        } else {
          showToast('Nie udało się wygenerować propozycji radaru');
        }
      } catch (err) {
        console.error('Radar proposals error:', err);
        showToast('Błąd połączenia z radarem');
      } finally {
        isLoadingRadar.value = false;
      }
    };

    const populateIdeas = async (ideaIds = null) => {
      isPopulatingIdeas.value = true;
      try {
        const res = await apiFetch('/api/radar/populate-ideas', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(ideaIds ? { idea_ids: ideaIds } : {}),
        });
        const data = await res.json();
        if (res.ok) {
          const n = (data.created || []).length;
          const done = (data.created || []).concat(data.updated || [], data.skipped || []);
          populatedIdeaIds.value = populatedIdeaIds.value.concat(done.map(c => c.idea_id));
          if (n > 0) {
            showToast(`Dodano ${n} kandydat(ów) do inboxa redakcyjnego.`);
          } else {
            showToast('Brak nowych kandydatów — duplikaty pominięte.');
          }
          await fetchCandidates();
          await fetchEditorialContext();
        } else {
          showToast(`Błąd radaru: ${data.detail || 'nieznany błąd'}`);
        }
      } catch (err) {
        console.error('Populate ideas error:', err);
        showToast('Błąd podczas dodawania pomysłów');
      } finally {
        isPopulatingIdeas.value = false;
        await refreshAuthQuotas();
      }
    };

    // ----------------------------------------------------
    // META GRAPH API PUBLISHING & INSIGHTS
    // ----------------------------------------------------
    const metaStatus = ref(null);
    const publishingPostId = ref(null);
    const publishTargetsByPost = ref({});

    const getPublishTargets = (card) => {
      const postId = card && card.post ? card.post.id : null;
      if (!postId) return ['instagram'];
      if (!publishTargetsByPost.value[postId]) {
        publishTargetsByPost.value[postId] = [...(card.post.publish_targets || ['instagram'])];
      }
      return publishTargetsByPost.value[postId];
    };

    const setPublishTargets = async (card, target, checked) => {
      const postId = card && card.post ? card.post.id : null;
      if (!postId) return;
      const current = new Set(getPublishTargets(card));
      if (checked) current.add(target); else current.delete(target);
      if (!current.size) {
        showToast('Wybierz co najmniej jedną platformę');
        publishTargetsByPost.value[postId] = [...getPublishTargets(card)];
        return;
      }
      const targets = [...current];
      publishTargetsByPost.value[postId] = targets;
      card.post.publish_targets = targets;
      try {
        await apiFetch(`/api/posts/${postId}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ publish_targets: targets }),
        });
      } catch (err) {
        console.error('Publish targets save failed:', err);
      }
    };
    const refreshingInsightsId = ref(null);
    // Persistent publish-failure feedback — a toast disappears, a modal stays
    // until dismissed. publishError = { message, title } | null.
    const publishError = ref(null);
    const openPublishError = (message, title) => {
      publishError.value = { message: message || 'Nieznany błąd publikacji', title: title || '' };
    };

    const fetchMetaStatus = async () => {
      try {
        const res = await apiFetch('/api/meta/status');
        metaStatus.value = await res.json();
      } catch (err) {
        console.error('Meta status error:', err);
      }
    };

    const metaBadgeTitle = computed(() => {
      const s = metaStatus.value;
      if (!s) return 'Meta Graph API: sprawdzanie…';
      if (!s.configured) return 'Meta Graph API: brak konfiguracji — uzupełnij META_UNIFIED_ACCESS_TOKEN i INSTAGRAM_BUSINESS_ACCOUNT_ID w .env';
      if (!s.token_valid) return 'Meta Graph API: unified token nieprawidłowy lub unieważniony';
      const parts = ['Meta Graph API: Unified Login połączony'];
      if (s.token_expiry_semantics === 'non_expiring') parts.push('token bez daty wygaśnięcia');
      if (s.token_expiry_semantics === 'expires' && s.token_expires_in_days != null) parts.push(`token wygasa za ${s.token_expires_in_days} dni`);
      if ((s.missing_scopes || []).length) parts.push(`brak uprawnień: ${s.missing_scopes.join(', ')}`);
      return parts.join(' — ');
    });

    const metaBadgeHasMissingScopes = computed(() => {
      const s = metaStatus.value;
      return !!s && (s.missing_scopes || []).length > 0;
    });

    const metaBadgeExpiresSoon = computed(() => {
      const s = metaStatus.value;
      return !!s && s.token_expiry_semantics === 'expires' && s.token_expires_in_days != null && s.token_expires_in_days < 7;
    });

    // Polls post state while the backend runs the publish in a background
    // task (container -> poll -> media_publish can take minutes for Reels).
    const pollPublishStatus = async (postId) => {
      const deadline = Date.now() + 360000; // 6 min — covers Reels processing
      while (Date.now() < deadline) {
        await new Promise(r => setTimeout(r, 3000));
        try {
          const res = await apiFetch(`/api/posts/${postId}`);
          if (!res.ok) continue;
          const post = await res.json();
          if (post.publish_status === 'published') {
            const link = post.permalink;
            const labels = { instagram: 'Instagram', facebook: 'Facebook', threads: 'Threads' };
            const targetLabel = (post.publish_targets || ['instagram']).map(t => labels[t] || t).join(', ');
            showToast(link ? `Opublikowano na: ${targetLabel}. Link skopiowany do schowka.` : `Opublikowano na: ${targetLabel}.`);
            if (link) copyText(link);
            await fetchKanban();
            return;
          }
          if (post.publish_status === 'failed') {
            openPublishError(post.publish_error || 'błąd Meta API');
            await fetchKanban();
            return;
          }
        } catch (_) { /* keep polling */ }
      }
      showToast('Meta wciąż przetwarza publikację — odśwież tablicę za chwilę.');
      await fetchKanban();
    };

    const publishCard = async (card) => {
      if (!card) return;
      const postId = card.post ? card.post.id : null;
      const targets = getPublishTargets(card);
      if (!postId) {
        showToast('Brak powiązanego posta dla tej karty');
        return;
      }
      if (!confirm(`Opublikować ten post na: ${targets.join(', ')}?\n\nAkcja nieodwracalna — upewnij się, że grafika i podpis są finalne.`)) return;
      publishingPostId.value = postId;
      try {
        const res = await apiFetch(`/api/posts/${postId}/publish`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ publish_targets: targets }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 202) {
          showToast('Publikacja rozpoczęta — Meta przetwarza media w tle…');
          await pollPublishStatus(postId);
        } else {
          const msg = Array.isArray(data.detail) ? data.detail.join(' ') : (data.detail || 'błąd Meta API');
          openPublishError(msg, card.title);
        }
      } catch (err) {
        console.error('Publish error:', err);
        showToast('Błąd połączenia podczas publikacji');
      } finally {
        publishingPostId.value = null;
      }
    };

    const hasInsights = (card) => {
      const ins = card && card.post ? card.post.insights : null;
      return ins && (ins.like_count != null || ins.reach != null || ins.impressions != null);
    };

    const refreshPostInsights = async (card) => {
      const postId = card && card.post ? card.post.id : null;
      if (!postId) return;
      refreshingInsightsId.value = postId;
      try {
        const res = await apiFetch(`/api/posts/${postId}/insights`);
        const data = await res.json();
        if (res.ok) {
          card.post.insights = data;
          showToast('Zaktualizowano metryki posta');
        } else {
          showToast(`Metryki: ${data.detail || 'błąd'}`);
        }
      } catch (err) {
        console.error('Insights error:', err);
        showToast('Błąd pobierania metryk');
      } finally {
        refreshingInsightsId.value = null;
      }
    };

    // ----------------------------------------------------
    // AUTO-PUBLISH SCHEDULING (local scheduler)
    // ----------------------------------------------------
    const scheduleInputs = ref({});

    const schedulePost = async (card) => {
      const postId = card && card.post ? card.post.id : null;
      const when = postId ? scheduleInputs.value[postId] : null;
      if (!postId || !when) return;
      try {
        const res = await apiFetch(`/api/posts/${postId}/schedule`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ scheduled_for: when }),
        });
        const data = await res.json();
        if (res.ok) {
          showToast(`Zaplanowano publikację: ${new Date(data.scheduled_for).toLocaleString('pl-PL')}`);
          await fetchKanban();
        } else {
          const msg = Array.isArray(data.detail) ? data.detail.join(' ') : (data.detail || 'błąd');
          showToast(`Planowanie nieudane: ${msg}`);
        }
      } catch (err) {
        console.error('Schedule error:', err);
        showToast('Błąd podczas planowania publikacji');
      }
    };

    const unschedulePost = async (card) => {
      const postId = card && card.post ? card.post.id : null;
      if (!postId) return;
      try {
        const res = await apiFetch(`/api/posts/${postId}/schedule`, { method: 'DELETE' });
        if (res.ok) {
          showToast('Anulowano zaplanowaną publikację');
          await fetchKanban();
        } else {
          const data = await res.json();
          showToast(`Błąd: ${data.detail || 'nieznany'}`);
        }
      } catch (err) {
        console.error('Unschedule error:', err);
        showToast('Błąd podczas anulowania planu');
      }
    };

    // ----------------------------------------------------
    // CREATOR PERSONA (mined from own IG captions)
    // ----------------------------------------------------
    const persona = ref(null);
    const personaLoading = ref(false);

    const fetchPersona = async () => {
      // /api/persona is admin-only; agents would hit an intentional 403.
      if (isAgent.value) return;
      try {
        const res = await apiFetch('/api/persona');
        persona.value = await res.json();
      } catch (err) {
        console.error('Persona fetch error:', err);
      }
    };

    let personaPollTimer = null;
    const stopPersonaPoll = () => {
      if (personaPollTimer) {
        clearTimeout(personaPollTimer);
        personaPollTimer = null;
      }
    };

    const pollPersonaRefresh = async (pollsLeft = 300) => {
      // ~5s interval, 25min cap — a full refresh is 50+ LLM calls
      if (pollsLeft <= 0) {
        personaLoading.value = false;
        stopPersonaPoll();
        showToast('Przekroczono czas oczekiwania — sprawdź status później');
        return;
      }
      try {
        const res = await apiFetch('/api/persona/refresh-status');
        const data = await res.json();
        if (data.status === 'done') {
          personaLoading.value = false;
          stopPersonaPoll();
          await fetchPersonaReviewData();
          showToast('Kandydat gotowy — sprawdź diff i zatwierdź');
        } else if (data.status === 'failed') {
          personaLoading.value = false;
          stopPersonaPoll();
          showToast(`Persona: ${data.error || 'błąd'}`);
        } else {
          personaPollTimer = setTimeout(() => pollPersonaRefresh(pollsLeft - 1), 5000);
        }
      } catch (err) {
        personaLoading.value = false;
        stopPersonaPoll();
        console.error('Persona status poll error:', err);
        showToast('Błąd sprawdzania statusu persony');
      }
    };

    const refreshPersona = async () => {
      personaLoading.value = true;
      stopPersonaPoll();
      try {
        const res = await apiFetch('/api/persona/refresh', { method: 'POST' });
        const data = await res.json();
        if (res.status === 202 || res.status === 409) {
          // 202 = started; 409 = a refresh is already running — poll either way
          showToast('Analityzuję personę w tle — to może potrwać kilka minut');
          pollPersonaRefresh();
        } else {
          personaLoading.value = false;
          showToast(`Persona: ${data.detail || 'błąd'}`);
        }
      } catch (err) {
        personaLoading.value = false;
        stopPersonaPoll();
        console.error('Persona refresh error:', err);
        showToast('Błąd analizy persony');
      }
    };

    // ----------------------------------------------------
    // AGENT BRIEF CONSOLE (Plan 044) — operator lifecycle for the
    // minimized agent persona brief: import legacy, generate draft,
    // edit, approve. Admin-only; agents never see this state.
    // ----------------------------------------------------
    const briefs = ref([]);
    const briefsLoading = ref(false);
    const briefDraftEdits = ref('');
    const briefActionError = ref('');
    const briefEditOpen = ref(false);
    const briefApproveArmed = ref(false);
    const personaVersions = ref([]);

    const fetchPersonaVersions = async () => {
      if (isAgent.value) return;
      try {
        const res = await apiFetch('/api/persona/versions');
        if (res.ok) {
          const data = await res.json();
          personaVersions.value = data.versions || [];
        }
      } catch (err) {
        console.error('Persona versions fetch error:', err);
      }
    };

    const fetchBriefs = async () => {
      if (isAgent.value) return;
      briefsLoading.value = true;
      try {
        const res = await apiFetch('/api/persona/briefs');
        if (res.ok) {
          const data = await res.json();
          briefs.value = data.briefs || [];
        }
      } catch (err) {
        console.error('Briefs fetch error:', err);
      } finally {
        briefsLoading.value = false;
      }
    };

    const activeBrief = computed(() => briefs.value.find(b => b.status === 'approved') || null);
    const draftBrief = computed(() => briefs.value.find(b => b.status === 'draft') || null);
    const activePersonaVersionNo = computed(() => {
      const active = personaVersions.value.find(v => v.status === 'active');
      if (active) return active.version_no;
      return (persona.value && persona.value.persona_version) || null;
    });
    const briefIsStale = computed(() =>
      !!(activeBrief.value && activePersonaVersionNo.value &&
        activeBrief.value.persona_version_no !== activePersonaVersionNo.value)
    );
    const briefStatusKey = computed(() => {
      if (activeBrief.value) return 'zatwierdzony';
      if (draftBrief.value) return 'draft';
      return 'brak';
    });
    const briefNeedsLegacyImport = computed(() =>
      personaVersions.value.length === 0 ||
      briefActionError.value.includes('No active persona version')
    );
    // Plan 062: operator-side discoverability — an active persona without any
    // approved brief means the agent reads `{"exists": false}` and writes
    // without a persona. Hidden as soon as an approved brief exists.
    const briefMissingBanner = computed(() =>
      !isAgent.value &&
      !!activePersonaVersionNo.value &&
      !activeBrief.value
    );
    const scrollToBriefConsole = async () => {
      briefConsoleMobileOpen.value = true;
      await nextTick();
      const consoleEl = document.getElementById('agent-brief-console');
      if (consoleEl) consoleEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
      const generateBtn = document.querySelector('[data-testid="brief-generate-btn"]');
      if (generateBtn) generateBtn.focus({ preventScroll: true });
    };

    const generateBriefDraft = async () => {
      briefActionError.value = '';
      briefApproveArmed.value = false;
      briefsLoading.value = true;
      try {
        const res = await apiFetch('/api/persona/briefs/generate', { method: 'POST' });
        const data = await res.json();
        if (!res.ok) {
          briefActionError.value = data.detail || 'Nie udało się wygenerować draftu';
          return;
        }
        briefDraftEdits.value = JSON.stringify(data.brief, null, 2);
        showToast('Wygenerowano draft briefu — sprawdź i zatwierdź');
        await fetchBriefs();
      } catch (err) {
        console.error('Brief generate error:', err);
        briefActionError.value = 'Błąd generowania draftu briefu';
      } finally {
        briefsLoading.value = false;
      }
    };

    const approveBrief = async (briefId) => {
      if (!briefId) return;
      // Two-step confirm: first click arms, second executes.
      if (!briefApproveArmed.value) {
        briefApproveArmed.value = true;
        return;
      }
      briefApproveArmed.value = false;
      briefActionError.value = '';
      let body = null;
      if (briefDraftEdits.value.trim()) {
        try {
          body = { brief: JSON.parse(briefDraftEdits.value) };
        } catch (err) {
          briefActionError.value = 'Edycja JSON jest nieparsowalna — popraw składnię albo wyczyść pole';
          return;
        }
      }
      briefsLoading.value = true;
      try {
        const res = await apiFetch(`/api/persona/briefs/${briefId}/approve`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: body ? JSON.stringify(body) : undefined,
        });
        const data = await res.json();
        if (!res.ok) {
          briefActionError.value = data.detail || 'Zatwierdzenie odrzucone';
          return;
        }
        showToast('Brief zatwierdzony — agent widzi teraz tę projekcję');
        await fetchBriefs();
      } catch (err) {
        console.error('Brief approve error:', err);
        briefActionError.value = 'Błąd zatwierdzania briefu';
      } finally {
        briefsLoading.value = false;
      }
    };

    const toggleBriefEdit = () => {
      briefEditOpen.value = !briefEditOpen.value;
      // Prefill with the stored draft when the operator opens the editor on
      // an existing draft (generate pre-fills it itself).
      if (briefEditOpen.value && !briefDraftEdits.value.trim() && draftBrief.value) {
        briefDraftEdits.value = JSON.stringify(draftBrief.value.brief, null, 2);
      }
    };

    const importLegacyPersona = async () => {
      briefActionError.value = '';
      try {
        const res = await apiFetch('/api/persona/import-legacy', { method: 'POST' });
        const data = await res.json();
        if (!res.ok) {
          briefActionError.value = data.detail || 'Import legacy nie powiódł się';
          return;
        }
        showToast(`Zaimportowano personę jako v${data.version_no} — możesz wygenerować brief`);
        await fetchPersonaVersions();
        await fetchPersona();
      } catch (err) {
        console.error('Import legacy error:', err);
        briefActionError.value = 'Błąd importu legacy persony';
      }
    };

    // ----------------------------------------------------
    // PERSONA REVIEW CONSOLE (Plan 032)
    // ----------------------------------------------------
    const personaSuggestions = ref([]);
    const personaSectionLoading = ref(false);
    const selectedSuggestionId = ref(null);
    const selectedCandidateVersion = ref(null);
    const candidateProfile = ref(null);
    const suggestionRejectNote = ref('');
    const suggestionAcceptArmedId = ref(null);
    const candidateActivateArmedNo = ref(null);
    const versionRejectArmedNo = ref(null);
    const rollbackArmedNo = ref(null);
    const personaReviewError = ref('');

    const PERSONA_FIELD_ORDER = [
      'style_summary', 'tone_traits', 'emoji_usage', 'sentence_style',
      'signature_phrases', 'do', 'dont', 'posts_analyzed', 'captions_analyzed',
      'avg_caption_length', 'emoji_post_ratio', 'question_post_ratio',
      'top_hashtags', 'sources', 'phrases_verified_in_corpus', 'validation_flags',
    ];
    const PERSONA_DIFF_IGNORED_KEYS = new Set([
      'exists', 'persona_version', 'persona_version_sha', 'candidate_version',
      'activated', 'captions_excluded_unedited_ai', 'game_memory', 'generated_at',
      'analysis_engine',
    ]);
    const SUGGESTION_ALLOWED_FIELDS = new Set([
      'tone_traits', 'emoji_usage', 'sentence_style', 'do', 'dont', 'style_summary',
    ]);
    const SUGGESTION_LIST_FIELDS = new Set(['tone_traits', 'do', 'dont']);
    const SUGGESTION_STRING_FIELDS = new Set(['emoji_usage', 'sentence_style', 'style_summary']);

    const escapeInvisible = (value) => {
      if (value === null || value === undefined) return '';
      let out = '';
      for (const ch of String(value)) {
        const cp = ch.codePointAt(0);
        const isControl = cp < 32 || cp === 127;
        const isAllowedWhitespace = ch === '\n' || ch === '\t';
        const isFormat = /\p{Cf}/u.test(ch);
        if ((isControl && !isAllowedWhitespace) || isFormat) {
          out += '\\u' + cp.toString(16).padStart(4, '0');
        } else {
          out += ch;
        }
      }
      return out;
    };

    const stablePersonaKey = (value) => {
      if (Array.isArray(value)) return `[${value.map(stablePersonaKey).join(',')}]`;
      if (value && typeof value === 'object') {
        return `{${Object.keys(value).sort().map(key => `${JSON.stringify(key)}:${stablePersonaKey(value[key])}`).join(',')}}`;
      }
      return JSON.stringify(value);
    };

    const personaFieldSort = (a, b) => {
      const ai = PERSONA_FIELD_ORDER.indexOf(a);
      const bi = PERSONA_FIELD_ORDER.indexOf(b);
      if (ai !== -1 || bi !== -1) return (ai === -1 ? 999 : ai) - (bi === -1 ? 999 : bi);
      return a.localeCompare(b);
    };

    const personaValueText = (value) => {
      if (value === null || value === undefined) return '—';
      if (typeof value === 'string') return escapeInvisible(value);
      if (Array.isArray(value)) return escapeInvisible(value.map(item => String(item)).join('\n'));
      if (typeof value === 'object') return escapeInvisible(JSON.stringify(value, null, 2));
      return escapeInvisible(String(value));
    };

    const diffListItems = (before, after) => {
      const a = Array.isArray(before) ? before.map(item => String(item)) : [];
      const b = Array.isArray(after) ? after.map(item => String(item)) : [];
      const dp = Array.from({ length: a.length + 1 }, () => new Array(b.length + 1).fill(0));
      for (let i = a.length - 1; i >= 0; i -= 1) {
        for (let j = b.length - 1; j >= 0; j -= 1) {
          dp[i][j] = a[i] === b[j]
            ? dp[i + 1][j + 1] + 1
            : Math.max(dp[i + 1][j], dp[i][j + 1]);
        }
      }
      const lines = [];
      let i = 0;
      let j = 0;
      while (i < a.length && j < b.length) {
        if (a[i] === b[j]) {
          lines.push({ kind: 'same', text: escapeInvisible(a[i]) });
          i += 1;
          j += 1;
        } else if (dp[i + 1][j] >= dp[i][j + 1]) {
          lines.push({ kind: 'removed', text: escapeInvisible(a[i]) });
          i += 1;
        } else {
          lines.push({ kind: 'added', text: escapeInvisible(b[j]) });
          j += 1;
        }
      }
      while (i < a.length) {
        lines.push({ kind: 'removed', text: escapeInvisible(a[i]) });
        i += 1;
      }
      while (j < b.length) {
        lines.push({ kind: 'added', text: escapeInvisible(b[j]) });
        j += 1;
      }
      return lines;
    };

    const diffFields = (baseProfile, candidateProfile) => {
      const base = baseProfile || {};
      const candidate = candidateProfile || {};
      const keys = Array.from(new Set([...Object.keys(base), ...Object.keys(candidate)]))
        .filter(key => !PERSONA_DIFF_IGNORED_KEYS.has(key))
        .sort(personaFieldSort);
      const rows = [];
      for (const key of keys) {
        const hasBefore = Object.prototype.hasOwnProperty.call(base, key);
        const hasAfter = Object.prototype.hasOwnProperty.call(candidate, key);
        const before = base[key];
        const after = candidate[key];
        if (hasBefore && hasAfter && stablePersonaKey(before) === stablePersonaKey(after)) continue;
        const type = !hasBefore ? 'added' : !hasAfter ? 'removed' : 'changed';
        const isList = Array.isArray(before) || Array.isArray(after);
        rows.push({
          field: key,
          type,
          beforeText: hasBefore ? personaValueText(before) : '—',
          afterText: hasAfter ? personaValueText(after) : '—',
          lines: isList ? diffListItems(before, after) : null,
        });
      }
      return rows;
    };

    const profileDisplayEntries = (profile) => {
      if (!profile || typeof profile !== 'object') return [];
      return Object.keys(profile)
        .filter(key => !PERSONA_DIFF_IGNORED_KEYS.has(key))
        .sort(personaFieldSort)
        .map(key => ({
          key,
          isList: Array.isArray(profile[key]),
          items: Array.isArray(profile[key]) ? profile[key].map(item => escapeInvisible(item)) : [],
          text: personaValueText(profile[key]),
        }));
    };

    const applySuggestionOperationsPreview = (baseProfile, operations) => {
      const patched = JSON.parse(JSON.stringify(baseProfile || {}));
      const errors = [];
      (operations || []).forEach((op, index) => {
        const label = `operacja ${index + 1}`;
        if (!op || typeof op !== 'object') {
          errors.push(`${label}: niepoprawny kształt`);
          return;
        }
        const hasIndex = op.item_index !== null && op.item_index !== undefined;
        if (!SUGGESTION_ALLOWED_FIELDS.has(op.field)) {
          errors.push(`${label}: pole ${op.field || '?'} jest niedozwolone`);
          return;
        }
        if (typeof op.value !== 'string' || !op.value) {
          errors.push(`${label}: wartość musi być niepustym tekstem`);
          return;
        }
        if (SUGGESTION_STRING_FIELDS.has(op.field)) {
          if (op.op !== 'replace_field' || hasIndex) {
            errors.push(`${label}: pole skalarne przyjmuje tylko replace_field bez indeksu`);
            return;
          }
          patched[op.field] = op.value;
          return;
        }
        if (!SUGGESTION_LIST_FIELDS.has(op.field)) {
          errors.push(`${label}: nieznany typ pola`);
          return;
        }
        const current = patched[op.field];
        if (!Array.isArray(current)) {
          errors.push(`${label}: aktywna persona nie ma listy ${op.field}`);
          return;
        }
        const items = [...current];
        if (op.op === 'append_item') {
          if (hasIndex) {
            errors.push(`${label}: append_item nie przyjmuje indeksu`);
            return;
          }
          items.push(op.value);
        } else if (op.op === 'remove_item') {
          if (hasIndex) {
            if (op.item_index >= items.length || items[op.item_index] !== op.value) {
              errors.push(`${label}: element do usunięcia nie pasuje do aktywnej persony`);
              return;
            }
            items.splice(op.item_index, 1);
          } else {
            const at = items.indexOf(op.value);
            if (at === -1) {
              errors.push(`${label}: element do usunięcia nie istnieje w aktywnej personie`);
              return;
            }
            items.splice(at, 1);
          }
        } else if (op.op === 'replace_field') {
          if (!hasIndex || op.item_index < 0 || op.item_index >= items.length) {
            errors.push(`${label}: element do podmiany nie istnieje w aktywnej personie`);
            return;
          }
          items[op.item_index] = op.value;
        } else {
          errors.push(`${label}: nieobsługiwana operacja ${op.op || '?'}`);
          return;
        }
        patched[op.field] = items;
      });
      return { profile: patched, errors };
    };

    const personaCandidates = computed(() =>
      personaVersions.value.filter(version => version.status === 'candidate')
    );
    const activePersonaVersion = computed(() =>
      personaVersions.value.find(version => version.status === 'active') || null
    );
    const personaHistory = computed(() => personaVersions.value);
    const activePersonaProfile = computed(() =>
      persona.value && persona.value.exists ? persona.value : null
    );
    const activeProfileEntries = computed(() => profileDisplayEntries(activePersonaProfile.value));
    const selectedSuggestion = computed(() =>
      personaSuggestions.value.find(row => row.id === selectedSuggestionId.value) || null
    );
    const selectedCandidateProfile = computed(() => {
      if (!candidateProfile.value || candidateProfile.value.version_no !== selectedCandidateVersion.value) return null;
      return candidateProfile.value.profile || null;
    });
    const candidateDiff = computed(() =>
      selectedCandidateProfile.value ? diffFields(activePersonaProfile.value, selectedCandidateProfile.value) : []
    );
    const suggestionOperations = computed(() => {
      const suggestion = selectedSuggestion.value;
      return suggestion && suggestion.patch && Array.isArray(suggestion.patch.operations)
        ? suggestion.patch.operations
        : [];
    });
    const suggestionPreview = computed(() => {
      const suggestion = selectedSuggestion.value;
      if (!suggestion) return null;
      if (!activePersonaProfile.value) {
        return {
          conflict: true,
          errors: ['Brak aktywnej persony — najpierw aktywuj kandydata'],
          diff: [],
        };
      }
      const applied = applySuggestionOperationsPreview(activePersonaProfile.value, suggestionOperations.value);
      const baseConflict = activePersonaVersionNo.value !== suggestion.base_version_no;
      const errors = [...applied.errors];
      if (baseConflict) {
        errors.unshift(`bazuje na v${suggestion.base_version_no}, aktywna jest v${activePersonaVersionNo.value || '?'}`);
      }
      return {
        conflict: baseConflict || applied.errors.length > 0,
        errors,
        diff: applied.errors.length ? [] : diffFields(activePersonaProfile.value, applied.profile),
      };
    });

    const describeSuggestionOperation = (op) => {
      if (!op) return '';
      const index = op.item_index !== null && op.item_index !== undefined ? `[${op.item_index}]` : '';
      return `${op.op} · ${op.field}${index} → ${escapeInvisible(op.value)}`;
    };

    const formatSuggestionEvidence = (item) => {
      if (!item || typeof item !== 'object') return escapeInvisible(item);
      const key = Object.keys(item)[0];
      return `${key}: ${escapeInvisible(item[key])}`;
    };

    const suggestionStatusClass = (status) => {
      if (status === 'pending') return 'bg-amber-500/15 text-amber-300';
      if (status === 'conflicted') return 'bg-red-500/15 text-red-300';
      if (status === 'accepted') return 'bg-emerald-500/10 text-emerald-400';
      return 'bg-subtle text-neutral-400';
    };

    const diffTypeLabel = (type) => {
      if (type === 'added') return 'dodane';
      if (type === 'removed') return 'usunięte';
      return 'zmienione';
    };

    const versionStatusClass = (status) => {
      if (status === 'active') return 'bg-emerald-500/10 text-emerald-400';
      if (status === 'candidate') return 'bg-amber-500/15 text-amber-300';
      if (status === 'rejected') return 'bg-red-500/10 text-red-300';
      return 'bg-subtle text-neutral-400';
    };

    const personaActionError = (prefix, data) => {
      const detail = data && data.detail ? data.detail : 'nieznany błąd';
      const msg = `${prefix}: ${detail}`;
      personaReviewError.value = msg;
      showToast(msg);
    };

    const selectPersonaCandidate = async (versionNo) => {
      selectedCandidateVersion.value = versionNo;
      candidateActivateArmedNo.value = null;
      versionRejectArmedNo.value = null;
      candidateProfile.value = null;
      if (!versionNo) return;
      try {
        const res = await apiFetch(`/api/persona/versions/${versionNo}`);
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
          candidateProfile.value = data;
        } else {
          personaActionError('Nie udało się pobrać kandydata', data);
        }
      } catch (err) {
        console.error('Candidate persona fetch error:', err);
        personaReviewError.value = 'Błąd pobierania profilu kandydata';
      }
    };

    const selectSuggestion = (suggestion) => {
      selectedSuggestionId.value = suggestion && suggestion.id ? suggestion.id : null;
      suggestionAcceptArmedId.value = null;
      suggestionRejectNote.value = '';
    };

    const fetchPersonaSuggestions = async () => {
      if (isAgent.value) return;
      try {
        const res = await apiFetch('/api/persona/suggestions?limit=100');
        if (res.ok) {
          const data = await res.json();
          personaSuggestions.value = data.suggestions || [];
        } else if (![403, 404].includes(res.status)) {
          personaReviewError.value = 'Nie udało się pobrać sugestii persony';
        }
      } catch (err) {
        console.error('Persona suggestions fetch error:', err);
        personaReviewError.value = 'Błąd pobierania sugestii persony';
      }
    };

    const fetchPersonaReviewData = async () => {
      if (isAgent.value) return;
      personaSectionLoading.value = true;
      personaReviewError.value = '';
      try {
        await Promise.all([
          fetchPersona(),
          fetchPersonaVersions(),
          fetchBriefs(),
          fetchPersonaSuggestions(),
        ]);
        const selectedNo = selectedCandidateVersion.value;
        const stillCandidate = personaCandidates.value.some(version => version.version_no === selectedNo);
        if (selectedNo && !stillCandidate) {
          selectedCandidateVersion.value = null;
          candidateProfile.value = null;
        } else if (selectedNo) {
          await selectPersonaCandidate(selectedNo);
        } else if (personaCandidates.value.length) {
          await selectPersonaCandidate(personaCandidates.value[0].version_no);
        }
        if (selectedSuggestionId.value && !personaSuggestions.value.some(row => row.id === selectedSuggestionId.value)) {
          selectSuggestion(null);
        }
      } finally {
        personaSectionLoading.value = false;
      }
    };

    const activateCandidate = async (versionNo) => {
      if (!versionNo) return;
      if (candidateActivateArmedNo.value !== versionNo) {
        candidateActivateArmedNo.value = versionNo;
        return;
      }
      candidateActivateArmedNo.value = null;
      personaReviewError.value = '';
      try {
        const res = await apiFetch(`/api/persona/versions/${versionNo}/activate`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          personaActionError('Aktywacja odrzucona', data);
          return;
        }
        showToast(`Persona v${versionNo} aktywowana`);
        selectedCandidateVersion.value = null;
        candidateProfile.value = null;
        await fetchPersonaReviewData();
      } catch (err) {
        console.error('Persona activate error:', err);
        personaReviewError.value = 'Błąd aktywacji kandydata';
      }
    };

    const rejectCandidate = async (versionNo) => {
      if (!versionNo) return;
      if (versionRejectArmedNo.value !== versionNo) {
        versionRejectArmedNo.value = versionNo;
        return;
      }
      versionRejectArmedNo.value = null;
      personaReviewError.value = '';
      try {
        const res = await apiFetch(`/api/persona/versions/${versionNo}/reject`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          personaActionError('Odrzucenie kandydata odrzucone', data);
          return;
        }
        showToast(`Kandydat v${versionNo} odrzucony`);
        if (selectedCandidateVersion.value === versionNo) {
          selectedCandidateVersion.value = null;
          candidateProfile.value = null;
        }
        await fetchPersonaReviewData();
      } catch (err) {
        console.error('Persona reject error:', err);
        personaReviewError.value = 'Błąd odrzucania kandydata';
      }
    };

    const rollbackToVersion = async (versionNo) => {
      if (!versionNo) return;
      if (rollbackArmedNo.value !== versionNo) {
        rollbackArmedNo.value = versionNo;
        return;
      }
      rollbackArmedNo.value = null;
      personaReviewError.value = '';
      try {
        const res = await apiFetch(`/api/persona/versions/${versionNo}/rollback`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          personaActionError('Rollback odrzucony', data);
          return;
        }
        showToast(`Wycofano do profilu v${versionNo} — aktywna jest v${data.version_no}`);
        await fetchPersonaReviewData();
      } catch (err) {
        console.error('Persona rollback error:', err);
        personaReviewError.value = 'Błąd rollbacku persony';
      }
    };

    const acceptSuggestion = async (suggestion) => {
      if (!suggestion || !suggestion.id) return;
      const hasFlags = Array.isArray(suggestion.flags) && suggestion.flags.length > 0;
      if (hasFlags && suggestionAcceptArmedId.value !== suggestion.id) {
        suggestionAcceptArmedId.value = suggestion.id;
        return;
      }
      suggestionAcceptArmedId.value = null;
      personaReviewError.value = '';
      try {
        const res = await apiFetch(`/api/persona/suggestions/${suggestion.id}/accept`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          personaActionError('Akceptacja sugestii odrzucona', data);
          await fetchPersonaReviewData();
          return;
        }
        showToast(`Sugestia zaakceptowana — aktywna persona v${data.resolution_version_no || '?'}`);
        selectSuggestion(null);
        await fetchPersonaReviewData();
      } catch (err) {
        console.error('Suggestion accept error:', err);
        personaReviewError.value = 'Błąd akceptacji sugestii';
      }
    };

    const rejectSuggestion = async (suggestion) => {
      if (!suggestion || !suggestion.id) return;
      personaReviewError.value = '';
      try {
        const res = await apiFetch(`/api/persona/suggestions/${suggestion.id}/reject`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ note: suggestionRejectNote.value || '' }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          personaActionError('Odrzucenie sugestii nie powiodło się', data);
          return;
        }
        showToast('Sugestia odrzucona');
        selectSuggestion(null);
        await fetchPersonaReviewData();
      } catch (err) {
        console.error('Suggestion reject error:', err);
        personaReviewError.value = 'Błąd odrzucania sugestii';
      }
    };

    // ----------------------------------------------------
    // API HEALTH (IG / FB Page / Threads) — status modal
    // ----------------------------------------------------
    const showHealthModal = ref(false);
    const healthStatus = ref(null);
    const llmStatus = ref(null);
    const healthLoading = ref(false);

    const fetchHealthStatus = async () => {
      healthLoading.value = true;
      try {
        const [socialRes, llmRes] = await Promise.all([
          apiFetch('/api/health/services'),
          apiFetch('/api/health/llm'),
        ]);
        healthStatus.value = await socialRes.json();
        llmStatus.value = await llmRes.json();
      } catch (err) {
        console.error('Health check error:', err);
      } finally {
        healthLoading.value = false;
      }
    };

    const openHealthModal = async () => {
      showHealthModal.value = true;
      await fetchHealthStatus();
    };

    const healthRows = computed(() => {
      const labels = {
        instagram: 'Instagram (Meta Graph)',
        facebook: 'Facebook Page',
        threads: 'Threads',
      };
      const data = healthStatus.value || {};
      const lifecycleLabels = {
        active: 'Aktywny',
        refresh_needed: 'Wymaga refresh',
        revoked: 'Unieważniony',
        expired: 'Wygasł',
        unconfigured: 'Wył.',
      };
      return Object.keys(labels).map((key) => {
        const s = data[key] || { configured: false, ok: false, detail: 'sprawdzanie…' };
        const lifecycle = s.status || (s.configured ? (s.ok ? 'active' : 'revoked') : 'unconfigured');
        const refreshNeeded = lifecycle === 'refresh_needed';
        return {
          key,
          label: labels[key],
          configured: !!s.configured,
          ok: !!s.ok,
          detail: s.detail || '',
          lifecycle,
          statusLabel: lifecycleLabels[lifecycle] || lifecycle,
          dotClass: refreshNeeded ? 'bg-amber-400' : s.ok ? 'bg-emerald-400' : s.configured ? 'bg-red-400' : 'bg-slate-600',
          statusClass: refreshNeeded ? 'text-amber-400' : s.ok ? 'text-emerald-400' : s.configured ? 'text-red-400' : 'text-neutral-400',
        };
      });
    });

    const llmRows = computed(() => {
      const labels = {
        botex_cloud: 'BoteX Cloud (free chat)',
        openrouter_research: 'OpenRouter (Tier 1 Research)',
        openrouter: 'OpenRouter (Tier 2 Copy)',
        openai: 'OpenAI',
        anthropic: 'Anthropic',
        ollama: 'Ollama (local)',
      };
      const data = llmStatus.value || {};
      return Object.keys(labels).map((key) => {
        const s = data[key] || { configured: false, ok: false, detail: '…' };
        return {
          key,
          label: labels[key],
          configured: !!s.configured,
          ok: !!s.ok,
          detail: s.detail || '',
          dotClass: s.ok ? 'bg-emerald-400' : s.configured ? 'bg-red-400' : 'bg-slate-600',
        };
      });
    });

    const healthDotClass = computed(() => {
      const rows = healthRows.value;
      if (!healthStatus.value) return 'bg-slate-600';
      if (rows.some((r) => r.configured && !r.ok)) return 'bg-red-400';
      if (rows.some((r) => r.ok)) return 'bg-emerald-400';
      return 'bg-amber-400';
    });


    const isDraggingCsv = ref(false);
    const isUploadingCsv = ref(false);

    const processCsvFile = async (file) => {
      if (!file) return;
      if (!file.name.toLowerCase().endsWith('.csv') && file.type !== 'text/csv') {
        showToast('Proszę wybrać plik w formacie .csv (np. wyeksportowany z BGG)');
        return;
      }
      isUploadingCsv.value = true;
      const formData = new FormData();
      formData.append('file', file);
      try {
        const res = await apiFetch('/api/collection/upload-csv', {
          method: 'POST',
          body: formData,
        });
        const data = await res.json();
        if (res.ok) {
          showToast(`Zaimportowano ${data.imported_count} gier z pliku CSV!`);
          await fetchGames();
          await fetchPublishers();
          await fetchHotness();
        } else {
          showToast(`Błąd importu CSV: ${data.detail || 'Błędny format pliku'}`);
        }
      } catch (err) {
        console.error('CSV upload error:', err);
        showToast('Wystąpił błąd podczas wgrywania pliku CSV');
      } finally {
        isUploadingCsv.value = false;
        isDraggingCsv.value = false;
      }
    };

    const handleCsvFileSelect = (event) => {
      const file = event.target.files ? event.target.files[0] : null;
      if (file) {
        processCsvFile(file);
      }
      if (event.target) event.target.value = '';
    };

    const handleCsvDrop = (event) => {
      isDraggingCsv.value = false;
      const file = event.dataTransfer?.files?.[0];
      if (file) {
        processCsvFile(file);
      }
    };

    const syncBGG = async () => {
      if (!bggUsername.value || !bggUsername.value.trim()) {
        showToast('Wpisz swój login z BGG lub zaimportuj plik CSV');
        return;
      }
      isSyncingBgg.value = true;
      try {
        const res = await apiFetch('/api/collection/sync', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ username: bggUsername.value.trim() }),
        });
        const data = await res.json();
        if (data.error) {
          showToast(data.error);
        } else {
          showToast(`Zsynchronizowano: ${data.synced_count} gier (${data.source})`);
          await fetchGames();
          await fetchPublishers();
          await fetchHotness();
        }
      } catch (err) {
        console.error('Sync BGG error:', err);
        showToast('Nie udało się połączyć z serwerem BGG');
      } finally {
        isSyncingBgg.value = false;
      }
    };

    const createIdeaForGame = async (game) => {
      try {
        const res = await apiFetch('/api/kanban', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            title: `Solo run: ${game.name}`,
            board_game_id: game.id,
            status: 'ideas',
            draft_notes: `Pierwsze wrażenia z partii solo w ${game.name}.`,
          }),
        });
        const createdCard = await res.json();
        showToast(`Utworzono kartę: Solo run: ${game.name}`);
        await fetchKanban();
        // Immediately activate card and jump into Studio 4K!
        setActiveCard(createdCard, 'photo');
      } catch (err) {
        console.error('Error creating card for game:', err);
      }
    };

    // ----------------------------------------------------
    // TAB 5: EKSPORT & PACZKI
    // ----------------------------------------------------
    const exportedPackages = ref([]);

    const approvedCards = computed(() => {
      return boardColumns.value.approved || [];
    });

    const fetchExports = async () => {
      try {
        const res = await apiFetch('/api/export/list');
        const data = await res.json();
        exportedPackages.value = data.packages || [];
      } catch (err) {
        console.error('Error fetching exports:', err);
      }
    };

    // Plan 010 Phase B: Cookie-based auth state (zero localStorage secrets)
    const authState = ref({
      checked: false,
      authenticated: false,
      role: null,
      auth_required: false,
      expires_at: null,
      agent_access_enabled: false,
      agent_configured: false,
      quotas: null,
    });
    const isAgent = computed(() => authState.value.role === 'agent');
    const visibleMoveColumns = computed(() => isAgent.value ? kanbanColumns.filter(c => AGENT_STAGES.includes(c.key)) : kanbanColumns);
    const moveColumnsForCard = (card) => {
      const base = visibleMoveColumns.value;
      if (!isAgent.value || !card || AGENT_STAGES.includes(card.status)) return base;
      const current = kanbanColumns.find(c => c.key === card.status);
      return current && !base.some(c => c.key === current.key) ? [current, ...base] : base;
    };
    const loginUsername = ref('');
    const loginPassword = ref('');
    const loginError = ref('');
    const loginSubmitting = ref(false);

    // Advisory collaborator presence (memory-only backend, no locking semantics)
    const PRESENCE_HEARTBEAT_MS = 15000;
    const presenceRoleLabels = { admin: 'Operator', agent: 'Asystent' };
    const myPresenceId = (() => {
      try {
        let id = sessionStorage.getItem('insta_presence_id');
        if (!id) {
          id = (globalThis.crypto && crypto.randomUUID)
            ? crypto.randomUUID()
            : `presence_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
          sessionStorage.setItem('insta_presence_id', id);
        }
        return id;
      } catch (_) {
        return `presence_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
      }
    })();
    const presenceByCard = ref({});
    let presenceInFlight = null;
    let presenceTimer = null;

    const presenceCardIdFor = (card) => {
      if (!appReady.value || !authState.value.authenticated) return null;
      if (!card || !canEditCard(card)) return null;
      return card.id;
    };

    const presenceEntriesForCard = (card) => {
      if (!card || !card.id) return [];
      return presenceByCard.value[card.id] || [];
    };

    const presenceSummaryForCard = (card) => {
      const entries = presenceEntriesForCard(card);
      if (!entries.length) return '';
      const counts = {};
      entries.forEach((entry) => {
        const role = entry && entry.role;
        if (!presenceRoleLabels[role]) return;
        counts[role] = (counts[role] || 0) + 1;
      });
      return Object.keys(counts).sort().map((role) => {
        const count = counts[role];
        return `${presenceRoleLabels[role]}${count > 1 ? ` ×${count}` : ''}`;
      }).join(' + ');
    };

    const presenceTitleForCard = (card) => {
      const summary = presenceSummaryForCard(card);
      return summary ? `Na tej karcie pracuje: ${summary}` : '';
    };

    const activePresenceSummary = computed(() => presenceSummaryForCard(activeKanbanCard.value));

    const sendPresenceHeartbeat = () => {
      if (presenceInFlight) return presenceInFlight;
      if (!appReady.value || !authState.value.authenticated || document.hidden) {
        return Promise.resolve();
      }
      const cardId = presenceCardIdFor(activeKanbanCard.value);
      presenceInFlight = (async () => {
        try {
          const res = await apiFetch('/api/presence/heartbeat', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ presence_id: myPresenceId, card_id: cardId }),
          });
          if (!res.ok) return;
          const data = await res.json();
          const next = data.presence || {};
          // Avoid a full-template re-render when nothing changed.
          if (JSON.stringify(next) !== JSON.stringify(presenceByCard.value)) {
            presenceByCard.value = next;
          }
        } catch (_) {
          // Presence is advisory; never surface errors or break editing.
        } finally {
          presenceInFlight = null;
        }
      })();
      return presenceInFlight;
    };

    watch(() => presenceCardIdFor(activeKanbanCard.value), () => {
      if (appReady.value) void sendPresenceHeartbeat();
    });

    const onPresenceVisibilityChange = () => {
      if (!document.hidden) {
        void sendPresenceHeartbeat();
      }
    };

    _onUnauthorized = () => {
      presenceByCard.value = {};
      authState.value = {
        ...authState.value,
        checked: true,
        authenticated: false,
        role: null,
        auth_required: true,
      };
    };

    const checkAuthMe = async () => {
      try {
        const res = await apiFetch('/api/auth/me');
        if (res.ok) {
          const data = await res.json();
          authState.value = {
            checked: true,
            authenticated: !!data.authenticated,
            role: data.role || null,
            auth_required: !!data.auth_required,
            expires_at: data.expires_at || null,
            agent_access_enabled: !!data.agent_access_enabled,
            agent_configured: !!data.agent_configured,
            quotas: data.quotas || null,
          };
          return !!data.authenticated;
        }
      } catch (_) {}
      authState.value = {
        ...authState.value,
        checked: true,
        authenticated: false,
        role: null,
        auth_required: true,
      };
      return false;
    };

    const refreshAuthQuotas = async () => {
      if (isAgent.value) {
        await checkAuthMe();
      }
    };

    // ----------------------------------------------------
    // Hash deep-links (Plan 024): #/kanban, #/photo[/<cardId>], #/copy[/<cardId>],
    // #/shelf, #/forum, #/export — so browser agents can bookmark/restore state.
    // ----------------------------------------------------
    const HASH_TAB_ALIASES = { pipeline: 'kanban', studio: 'photo' };
    const buildHash = (tab, card) => {
      if (card && (tab === 'photo' || tab === 'copy')) return `#/${tab}/${card.id}`;
      return `#/${tab}`;
    };
    let applyingHash = false;
    const applyHashFromLocation = async () => {
      const raw = window.location.hash.replace(/^#\/?/, '');
      if (!raw) return;
      const [rawTab, rawCardId] = raw.split('/');
      const mappedTab = HASH_TAB_ALIASES[rawTab] || rawTab;
      if (!tabs.some(t => t.id === mappedTab)) return;
      applyingHash = true;
      try {
        if (rawCardId) {
          const found = findCardById(rawCardId);
          if (found) {
            if (activeKanbanCard.value && activeKanbanCard.value.id === found.id) {
              activeTab.value = mappedTab;
            } else {
              await setActiveCard(found, mappedTab);
            }
          } else {
            // Card no longer exists — fall back to the bare tab without throwing
            activeTab.value = mappedTab;
          }
        } else {
          activeTab.value = mappedTab;
        }
      } finally {
        applyingHash = false;
      }
    };
    watch([activeTab, () => activeKanbanCard.value && activeKanbanCard.value.id], ([newTab, newCardId], [oldTab]) => {
      if (newTab !== oldTab) {
        window.scrollTo({ top: 0, behavior: 'auto' });
      }
      if (!appReady.value || applyingHash) return;
      history.replaceState(null, '', buildHash(newTab, activeKanbanCard.value));
    });

    const refreshBoardIfRelevant = async () => {
      if (!appReady.value) return;
      if (activeTab.value !== 'kanban') return;
      if (document.hidden) return;
      if (boardDragActive.value) return;
      if (boardAutoRefreshInFlight) return;
      boardAutoRefreshInFlight = true;
      try {
        await fetchKanban({ silent: true });
      } finally {
        boardAutoRefreshInFlight = false;
      }
    };

    watch(activeTab, (newTab, oldTab) => {
      void ensureTabData(newTab);
      if (newTab === 'kanban' && oldTab !== 'kanban') {
        void refreshBoardIfRelevant();
      }
    });

    const onBoardVisibilityChange = () => {
      if (!document.hidden) {
        void refreshBoardIfRelevant();
      }
    };

    // Readiness attributes on #app (Plan 024): the mount container's own
    // attributes are NOT part of Vue's in-DOM template compilation, so
    // `:data-app-ready` on <div id="app"> would never render. Sync them
    // imperatively instead — browser agents query [data-app-ready="true"].
    watchEffect(() => {
      const el = document.getElementById('app');
      if (!el) return;
      el.dataset.appReady = appReady.value ? 'true' : 'false';
      el.dataset.authRole = (authState.value && authState.value.role) || 'unauthenticated';
      el.dataset.tabDataLoading = tabDataLoading.value ? 'true' : 'false';
    });

    // Lazy per-tab startup data. The cloud-tunnel path makes every serial
    // round trip visible, so only the operational board and the Meta badge block
    // first paint; heavier tab datasets are fetched once when their tab opens.
    const loadDataOnce = (key, loader) => {
      if (!initialDataPromises.has(key)) {
        initialDataPromises.set(key, Promise.resolve().then(loader));
      }
      return initialDataPromises.get(key);
    };
    const tabDataLoaders = (tab) => {
      const groups = {
        photo: [['games', fetchGames]],
        copy: [
          ['games', fetchGames],
          ['copyEngineStatus', fetchCopyEngineStatus],
          ['personaReviewData', fetchPersonaReviewData],
        ],
        shelf: [
          ['games', fetchGames],
          ['hotness', fetchHotness],
          ['publishers', fetchPublishers],
          ...(isAgent.value ? [] : [['signatures', fetchSignatures]]),
        ],
        candidates: [
          ['candidates', fetchCandidates],
          ['editorialContext', fetchEditorialContext],
        ],
        forum: [['forumThreads', () => fetchForumThreads(false)]],
        export: [['exports', fetchExports]],
      };
      return groups[tab] || [];
    };
    const ensureTabData = async (tab) => {
      const loaders = tabDataLoaders(tab);
      if (!loaders.length) return;
      tabDataLoading.value = true;
      try {
        await Promise.allSettled(loaders.map(([key, loader]) => loadDataOnce(key, loader)));
      } finally {
        tabDataLoading.value = false;
      }
    };

    const loadInitialData = async () => {
      const startupTasks = [fetchKanban()];
      if (authState.value.role !== 'agent') {
        startupTasks.push(fetchMetaStatus());
      }
      await Promise.allSettled(startupTasks);
      await applyHashFromLocation();
      await ensureTabData(activeTab.value);
      appReady.value = true;
      void sendPresenceHeartbeat();
    };

    const submitLogin = async () => {
      loginError.value = '';
      loginSubmitting.value = true;
      try {
        const res = await apiFetch('/api/auth/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            username: loginUsername.value.trim() || null,
            password: loginPassword.value,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          loginError.value = data.detail || 'Logowanie nie powiodło się.';
          return;
        }
        loginPassword.value = '';
        authState.value = {
          checked: true,
          authenticated: true,
          role: data.role || 'admin',
          auth_required: true,
          expires_at: data.expires_at || null,
          agent_access_enabled: !!data.agent_access_enabled,
          agent_configured: !!data.agent_configured,
          quotas: data.quotas || null,
        };
        await loadInitialData();
      } catch (err) {
        loginError.value = 'Błąd połączenia z serwerem.';
      } finally {
        loginSubmitting.value = false;
      }
    };

    const logout = async () => {
      activeKanbanCard.value = null;
      await sendPresenceHeartbeat();
      try {
        await apiFetch('/api/auth/logout', { method: 'POST' });
      } catch (_) {}
      authState.value = {
        ...authState.value,
        checked: true,
        authenticated: false,
        role: null,
        quotas: null,
      };
      boardColumns.value = { ideas: [], preparing: [], studio: [], approved: [], scheduled: [], published: [], archived: [] };
      boardLoaded.value = false;
      boardLoading.value = false;
      boardFetchedAt.value = null;
      boardColumnsFingerprint = '';
      boardDragActive.value = false;
      kanbanRequestSeq += 1;
      presenceByCard.value = {};
      appReady.value = false;
      activeKanbanCard.value = null;
      captionConflict.value = null;
      captionBaseVersion.value = null;
      clearTimeout(captionSaveTimer);
      games.value = [];
      publishers.value = [];
      publisherFilter.value = '';
      signatures.value = [];
      forumThreads.value = [];
      candidates.value = [];
      selectedCandidateId.value = '';
      selectedCandidate.value = null;
      editorialContext.value = null;
      exportedPackages.value = [];
      initialDataPromises.clear();
      tabDataLoading.value = false;
      showNewCardModal.value = false;
      showEditCardModal.value = false;
      showHealthModal.value = false;
      auditEvents.value = [];
      auditLogOpen.value = false;
      auditStatusText.value = '';
      postComments.value = [];
      preflightData.value = null;
      dryRunResult.value = null;
      handoffNoteInput.value = '';
      handoffStatusText.value = '';
      loginPassword.value = '';
      loginError.value = '';
    };

    const toggleAgentAccess = async () => {
      const next = !authState.value.agent_access_enabled;
      try {
        const res = await apiFetch('/api/auth/agent-access', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: next }),
        });
        if (res.ok) {
          const data = await res.json();
          authState.value.agent_access_enabled = !!data.agent_access_enabled;
          showToast(data.agent_access_enabled ? 'Dostęp Asystenta włączony' : 'Dostęp Asystenta wstrzymany (sesje unieważnione)');
        }
      } catch (_) {
        showToast('Nie udało się zmienić dostępu Asystenta');
      }
    };

    onMounted(async () => {
      window.addEventListener('hashchange', applyHashFromLocation);
      const ok = await checkAuthMe();
      if (ok) {
        await loadInitialData();
      }
      document.addEventListener('visibilitychange', onBoardVisibilityChange);
      document.addEventListener('visibilitychange', onPresenceVisibilityChange);
      boardRefreshTimer = setInterval(refreshBoardIfRelevant, BOARD_REFRESH_INTERVAL_MS);
      presenceTimer = setInterval(() => { void sendPresenceHeartbeat(); }, PRESENCE_HEARTBEAT_MS);

      // Modal a11y: focus moves into the dialog on open, returns on close, Tab is trapped
      let modalPrevFocus = null;
      const onModalToggle = async (open) => {
        if (open) {
          modalPrevFocus = document.activeElement;
          await nextTick();
          const dlg = document.querySelector('[role="dialog"], [role="alertdialog"]');
          if (!dlg) return;
          const target = dlg.querySelector('input, select, textarea') || dlg.querySelector('button');
          if (!dlg.hasAttribute('tabindex')) dlg.setAttribute('tabindex', '-1');
          (target || dlg).focus();
        } else if (modalPrevFocus && document.contains(modalPrevFocus)) {
          modalPrevFocus.focus();
          modalPrevFocus = null;
        }
      };
      watch(showNewCardModal, onModalToggle);
      watch(showEditCardModal, onModalToggle);
      watch(showHealthModal, onModalToggle);
      watch(publishError, onModalToggle);
      watch(mediaReplacePrompt, onModalToggle);

      window.addEventListener('keydown', (e) => {
        if (e.key === 'Tab') {
          const dlg = document.querySelector('[role="dialog"], [role="alertdialog"]');
          if (!dlg) return;
          const focusables = dlg.querySelectorAll('button, input, select, textarea, a[href]');
          if (!focusables.length) return;
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
          else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
          return;
        }
        if (e.key !== 'Escape') return;
        if (mediaReplacePrompt.value) { resolveMediaReplace('cancel'); return; }
        if (publishError.value) { publishError.value = null; return; }
        if (showHealthModal.value) { showHealthModal.value = false; return; }
        if (showEditCardModal.value) { showEditCardModal.value = false; return; }
        if (showNewCardModal.value) { showNewCardModal.value = false; }
      });
      loadRadarThemes();
    });

    onBeforeUnmount(() => {
      if (boardRefreshTimer) {
        clearInterval(boardRefreshTimer);
        boardRefreshTimer = null;
      }
      if (presenceTimer) {
        clearInterval(presenceTimer);
        presenceTimer = null;
      }
      document.removeEventListener('visibilitychange', onBoardVisibilityChange);
      document.removeEventListener('visibilitychange', onPresenceVisibilityChange);
    });

    return {
      activeTab,
      tabs,
      onTabKeydown,
      toastMessage,
      toastType,
      showToast,
      dismissToast,
      boardLoading,
      boardLoaded,
      boardFetchedAt,
      boardFetchedAtLabel,
      appReady,
      clampPhotoSettings,
      ENHANCEMENT_PRESETS,
      applyEnhancementPreset,
      visibleGames,
      shelfDisplayLimit,
      showMoreGames,
      // Candidates inbox
      candidates,
      candidatesLoading,
      selectedCandidateId,
      selectedCandidate,
      editorialContext,
      candidateFilters,
      candidateDecision,
      candidateDecisionLoading,
      candidateDecisionProblem,
      mergeTargetCandidates,
      candidateStatusLabels,
      candidateRelationLabels,
      candidateSourceLabels,
      candidateTimeLabels,
      candidateMediaLabels,
      candidateStatusClass,
      onCandidateStatusFilterChange,
      fetchCandidates,
      fetchEditorialContext,
      selectCandidate,
      submitCandidateDecision,
      formatConfidence,
      hasShelfContext,
      formatEvidenceUrl,
      // Active Project
      activeKanbanCard,
      presenceEntriesForCard,
      presenceSummaryForCard,
      presenceTitleForCard,
      activePresenceSummary,
      setActiveCard,
      clearActiveCard,
      approveActiveCard,
      exportActiveCard,
      approveCard,
      exportCard,
      approvedCards,
      // Kanban
      kanbanColumns,
      boardColumns,
      mobileKanbanStage,
      shelfImportMobileOpen,
      personaReviewMobileOpen,
      briefConsoleMobileOpen,
      // Plan 071: attention bar
      attention,
      attentionExpanded,
      attentionTotal,
      attentionHasItems,
      fetchAttention,
      openAttentionCard,
      openAttentionCandidates,
      showNewCardModal,
      newCardTitle,
      newCardGameId,
      newCardDraftNotes,
      newCardIsTest,
      openNewCardModal,
      submitNewCard,
      showEditCardModal,
      editCardData,
      openEditCardModal,
      submitEditCard,
      moveCard,
      postponeCard,
      formatDateTime,
      // Photo 4K
      uploadedImagePath,
      uploadedImageName,
      isUploadedVideo,
      uploadedVideoUrl,
      selectedGameId,
      onStudioGameChange,
      isProcessingPhoto,
      isRenderingSpotlight,
      isRenderingRadar,
      photoPreviewUrl,
      renderedSpotlightUrl,
      graphicHook,
      radarCategory,
      radarThemes,
      radarThemeId,
      radarLayout,
      photoSettings,
      isDraggingPhoto,
      uploadPhoto,
      handlePhotoDrop,
      processPhotoFile,
      processPhotoPreview,
      detailPreview,
      detailLoading,
      detailPosition,
      detailSplit,
      detailOpen,
      openDetailPreview,
      refreshDetailPreview,
      pickDetailPosition,
      renderSpotlight4K,
      renderRadarTemplate,
      customGameTitle,
      uploadedImageUrl,
      studioMode,
      studioSteps,
      cropAspectCss,
      isSavingPhoto,
      useProcessedPhoto,
      autoWhiteBalance,
      carouselMediaCount,
      cropZoom,
      cropCx,
      cropCy,
      cropTouched,
      cropFrameRef,
      cropImgStyle,
      isCropDragging,
      onCropDown,
      onCropMove,
      onCropUp,
      onCropWheel,
      resetCrop,
      measureCropFrame,
      // Copywriter
      copySelectedGameId,
      onCopyGameChange,
      creatorNotes,
      onNotesInput,
      saveNotesToActiveCard,
      onCaptionInput,
      saveCaptionToActiveCard,
      onThreadsInput,
      saveThreadsToActiveCard,
      saveFirstComment,
      notesWordCount,
      isGeneratingHooks,
      generatedHooks,
      hookDiversityWarnings,
      maxHookSimilarity,
      selectedHookVariant,
      hookLabels,
      selectedTone,
      onToneChange,
      copyGameRef,
      bggSearchQuery,
      bggSearchResults,
      bggSearching,
      contentAngle,
      angleLabels,
      versusGame,
      versusQuery,
      versusResults,
      versusSearching,
      onContentAngleChange,
      onVersusSearchInput,
      pickVersusGame,
      clearVersusGame,
      onBggSearchInput,
      pickBggGame,
      clearGameRef,
      toneLabels,
      activeCaption,
      threadsCaption,
      firstComment,
      activeHashtagCount,
      hashtagCountValid,
      validationMessage,
      generateHooks,
      selectHook,
      isComposingCaption,
      generationPhase,
      generationElapsed,
      pendingCaptionProposal,
      captionUndoSnapshot,
      captionBaseVersion,
      captionConflict,
      resolveCaptionConflictUseServer,
      resolveCaptionConflictKeepMine,
      copyCaptionConflictMine,
      composeSelectedCaption,
      applyCaptionProposal,
      undoCaptionApply,
      clearPendingCaptionProposal,
      sanitizeCaption,
      copyCaptionToClipboard,
      copyText,
      renderedMockupUrl,
      isGeneratingMockup,
      generateMockupPng,
      // Shelf
      games,
      searchQuery,
      debouncedSearch,
      bggUsername,
      isSyncingBgg,
      syncBGG,
      isDraggingCsv,
      isUploadingCsv,
      handleCsvFileSelect,
      handleCsvDrop,
      processCsvFile,
      hotnessList,
      hotnessMeta,
      hotnessSourceLabel,
      hotnessIsFallback,
      shelfSort,
      shelfFilterPlayers,
      shelfFilterMaxTime,
      shelfFilterMinRating,
      shelfFiltersActive,
      clearShelfFilters,
      forumThreads,
      isFetchingForum,
      forumFilterSolo,
      forumFilterGame,
      forumCategory,
      setForumCategory,
      forumHasFilters,
      clearForumFilters,
      fetchForumThreads,
      synthesizeThread,
      publishers,
      publisherFilter,
      filteredPublishers,
      hasDistinctThreadsHandle,
      verifyPub,
      newPubName,
      newPubHandle,
      newPubThreadsHandle,
      editingPubId,
      editPubName,
      editPubHandle,
      editPubThreadsHandle,
      editPubVerified,
      addPublisher,
      startEditPub,
      savePubEdit,
      deletePub,
      signatures,
      newSigName,
      newSigKind,
      newSigContent,
      editingSigId,
      editSig,
      addSignature,
      startEditSig,
      saveSigEdit,
      deleteSig,
      setSigDefault,
      insertSignature,
      createIdeaForGame,
      // Proactive Radar
      radarReport,
      isLoadingRadar,
      isPopulatingIdeas,
      populatedIdeaIds,
      fetchRadarProposals,
      populateIdeas,
      // Meta Publishing
      metaStatus,
      metaBadgeTitle,
      metaBadgeHasMissingScopes,
      metaBadgeExpiresSoon,
      fetchMetaStatus,
      publishCard,
      getPublishTargets,
      setPublishTargets,
      publishingPostId,
      hasInsights,
      refreshPostInsights,
      refreshingInsightsId,
      // Scheduling
      scheduleInputs,
      schedulePost,
      unschedulePost,
      // Persona
      persona,
      personaLoading,
      fetchPersona,
      personaSuggestions,
      personaSectionLoading,
      selectedSuggestionId,
      selectedSuggestion,
      selectedCandidateVersion,
      candidateProfile,
      selectedCandidateProfile,
      suggestionRejectNote,
      suggestionAcceptArmedId,
      candidateActivateArmedNo,
      versionRejectArmedNo,
      rollbackArmedNo,
      personaReviewError,
      personaCandidates,
      activePersonaVersion,
      personaHistory,
      activePersonaProfile,
      activeProfileEntries,
      candidateDiff,
      suggestionOperations,
      suggestionPreview,
      escapeInvisible,
      diffFields,
      describeSuggestionOperation,
      formatSuggestionEvidence,
      suggestionStatusClass,
      diffTypeLabel,
      versionStatusClass,
      selectPersonaCandidate,
      selectSuggestion,
      fetchPersonaSuggestions,
      fetchPersonaReviewData,
      activateCandidate,
      rejectCandidate,
      rollbackToVersion,
      acceptSuggestion,
      rejectSuggestion,
      // Agent brief console (Plan 044)
      briefs,
      briefsLoading,
      briefDraftEdits,
      briefActionError,
      briefEditOpen,
      briefApproveArmed,
      personaVersions,
      activeBrief,
      draftBrief,
      activePersonaVersionNo,
      briefIsStale,
      briefStatusKey,
      briefNeedsLegacyImport,
      briefMissingBanner,
      scrollToBriefConsole,
      fetchBriefs,
      fetchPersonaVersions,
      generateBriefDraft,
      approveBrief,
      toggleBriefEdit,
      importLegacyPersona,
      refreshPersona,
      publishError,
      openPublishError,
      // API health
      showHealthModal,
      healthStatus,
      llmStatus,
      healthLoading,
      healthRows,
      llmRows,
      healthDotClass,
      fetchHealthStatus,
      openHealthModal,
      // Copy engine
      copyEngineStatus,
      copyEngineStatusText,
      fetchCopyEngineStatus,
      selectedProvider,
      setProvider,
      availableProviders,

      // Exports
      exportedPackages,
      fetchExports,

      // Plan 005: Card details & non-DnD stage controls
      expandedCardDetails,
      toggleCardDetails,
      studioStagePills,
      getStageLabel,
      getPrevStage,
      getNextStage,
      stepCardStage,
      isAgent,
      canEditCard,
      activeCardReadOnly,
      visibleMoveColumns,
      moveColumnsForCard,
      refreshAuthQuotas,
      getHandoffBadge,
      getHandoffLabel,
      formatDateTimeWithSeconds,
      getAuditActionLabel,
      formatAuditEventDetail,
      auditCaptionVersions,
      captionHistoryEvents,
      captionDraftVsFinal,

      // Plan 017: Inbound IG comments
      postComments,
      commentsLoading,
      replyDrafts,
      cardUnread,
      replyingCommentId,
      loadPostComments,
      sendReply,

      // Plan 018: Post metrics snapshots
      metricsHistory,
      loadMetricsHistory,
      getMetricsPickups,

      // Plan 019: Duplicate card
      duplicateCard,

      // Plan 072: card quick actions
      setThreadsOnly,

      // Plan 070: rejected lane
      rejectedCards,
      REJECTION_REASONS,
      getRejectionReasonLabel,
      rejectForm,
      openRejectForm,
      cancelRejectForm,
      rejectCard,
      restoreCard,
      purgeCard,

      // Plan 010 Phase B: Auth & session controls
      authState,
      loginUsername,
      loginPassword,
      loginError,
      loginSubmitting,
      submitLogin,
      logout,
      toggleAgentAccess,

      // Plan 021: Untrusted agent guardrails, deterministic cropper, handoff, preflight, dry-run & audit
      uploadStatusText,
      uploadErrorText,
      setAutoCropPreset,
      centerCrop,
      nudgeCrop,
      stepCropZoom,
      onNumericCropInput,
      cropReadoutText,
      handoffNoteInput,
      handoffStatusText,
      preflightData,
      preflightLoading,
      dryRunResult,
      dryRunLoading,
      previewPlatform,
      previewCaptionExpanded,
      auditLogOpen,
      auditEvents,
      auditLoading,
      auditStatusText,
      activePreviewCaption,
      activePreviewThreads,
      activePreviewHashtagCount,
      loadPreflight,
      runDryRun,
      toggleIsTestCard,
      saveHandoff,
      loadAuditLog,
      toggleAuditLog,
      revertAuditEvent,

      // Plan 053: ops catalog panel, perspective picker, luminance histogram
      photoOpsCatalog,
      photoOpsCatalogLoaded,
      photoOpsCatalogLoading,
      photoOpsCatalogError,
      photoOpsMode,
      photoOpsDraft,
      opsCatalogById,
      hasPerspectiveOp,
      isFramingOp,
      compileBasicOps,
      seedOpsDraft,
      setPhotoOpsMode,
      findOpsDraft,
      opsParamWarn,
      opsParamJsonText,
      onOpsParamJson,
      opsJsonErrors,
      perspectiveQuad,
      perspectiveMode,
      togglePerspectiveMode,
      resetPerspective,
      perspDisplayPoints,
      perspSvgPoints,
      PERSPECTIVE_LABELS,
      onPerspHandleDown,
      onPerspHandleMove,
      onPerspHandleUp,
      onPerspHandleKey,
      photoHistogram,
      histCanvasRef,
      updateHistogram,
      drawHistogram,
      loadPhotoOpsCatalog,

      // Plan 081: Studio slide manager
      isVideoPath,
      isUploadingMedia,
      isSavingSlides,
      currentSlidePaths,
      slidePreviewIndex,
      slidePreviewPath,
      slideDetails,
      slideUrl,
      slideFileName,
      slideKind,
      slideKindLabel,
      slideMeta,
      loadSlideDetails,
      saveSlides,
      moveSlide,
      removeSlide,
      setFirstSlide,
      requestRemoveSlide,
      slideConfirmDeleteIndex,
      mediaReplacePrompt,
      resolveMediaReplace,
      lastSlideSourcePath,
    };
  },
});

app.mount('#app');
