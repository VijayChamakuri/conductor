-- Milestone 7a gained a third split: held-out tasks from families never
-- trained on (ADR 0015). Widen rl_rewards.split to accept it.

ALTER TABLE rl_rewards DROP CONSTRAINT rl_rewards_split_check;

ALTER TABLE rl_rewards ADD CONSTRAINT rl_rewards_split_check
    CHECK (split IN ('train', 'heldout', 'heldout_unseen'));
