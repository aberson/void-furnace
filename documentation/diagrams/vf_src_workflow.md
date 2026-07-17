```mermaid
flowchart TD
    CLI[void_furnace tick<br/>main.py: cmd_tick]
    CLI --> Tick[orchestrator.tick]

    Tick --> Lock{lockfile<br/>acquired?}
    Lock -- no --> NoopLock[emit ticks.jsonl<br/>decision=already-running] --> End([exit 0])
    Lock -- yes --> Iter[read open iteration_id<br/>state.iteration_current]

    Iter --> Sweep[recovery.sweep<br/>4 enumerated cases]
    Sweep --> Paused{factory:paused<br/>on any repo?}
    Paused -- yes --> NoopPaused[ticks.jsonl decision=factory-paused-label] --> End
    Paused -- no --> Budget{daily usd_signal<br/>over budget?}
    Budget -- yes --> PauseSelf[add factory:paused<br/>to anchor issue] --> NoopBudget[ticks.jsonl decision=budget-exceeded] --> End

    Budget -- no --> Pick[_pick_next_action<br/>priority order]

    subgraph Picker [Picker — first match wins]
        direction TB
        P1[1. auto-merge<br/>PR has factory:approved]
        P2[2. fix-pr<br/>PR has factory:needs-fix]
        P3[3. validate<br/>PR has factory:needs-review]
        P4[4. implement<br/>issue has factory:accepted]
        P5[5. triage<br/>issue has factory:triaging]
        P1 --> P2 --> P3 --> P4 --> P5
    end

    Pick --> Picker
    Picker --> Action{action picked?}
    Action -- no --> NoopNo[ticks.jsonl decision=no-eligible-issues] --> End

    Action -- yes --> R4{action == fix-pr?}
    R4 -- yes --> Ceil[_check_escalation_ceilings<br/>cost / time / convergence]
    Ceil --> Trip{any gate tripped?}
    Trip -- yes --> Escalate[apply factory:needs-human<br/>record escalation_reasons] --> NoopCeil[ticks.jsonl decision=ceiling-*] --> End
    Trip -- no --> Dispatch
    R4 -- no --> Dispatch[_dispatch_workflow<br/>inside _heartbeat]

    Dispatch --> WF{action.kind}
    WF -- triage --> Triage[workflows/triage.py<br/>Planner role]
    WF -- implement --> Coder[workflows/coder.py<br/>Coder role]
    WF -- validate --> Critic[workflows/validator.py<br/>Critic role — holdout: never sees coder artifacts]
    WF -- fix-pr --> Coder
    WF -- auto-merge --> Merge[workflows/auto_merge.py<br/>gh pr merge]

    Triage --> Telem
    Coder --> Telem
    Critic --> Telem
    Merge --> Telem

    Telem[emit ticks.jsonl<br/>decision=dispatched<br/>+ cost_ledger.jsonl row<br/>+ runs/&lt;run_id&gt;/ artifacts] --> End

    Dispatch -. SubprocessUnkillable .-> Unkill[label issue factory:needs-human<br/>release target lock<br/>ticks.jsonl decision=subprocess-unkillable] --> End

    subgraph IssueLabels [Target-repo issue label state machine]
        direction LR
        L0((factory:triaging)) -- triage accepts --> L1((factory:accepted))
        L1 -- coder opens PR --> L2((factory:in-progress + PR labeled needs-review))
        L2 -- critic PASS --> L3((PR labeled factory:approved))
        L2 -- critic FAIL --> L4((PR labeled factory:needs-fix))
        L4 -- next fix-pr tick --> L2
        L3 -- auto-merge --> L5((PR merged, issue closed))
        L4 -. R4 ceiling / fix budget .-> L6((factory:needs-human))
    end

    subgraph IterationOps [Out-of-band CLI — operator-driven]
        direction TB
        IS[iteration start &lt;issues&gt;<br/>captures factory_version,<br/>target_version, governance_sha]
        IE[iteration end &lt;id&gt;<br/>computes aggregates,<br/>auto-fires retro workflow]
        IA[iteration aggregate &lt;id&gt;]
        IC[iteration score &lt;id&gt;<br/>5 gates + HI diagnostics]
        IS --> IE --> IA --> IC
    end
