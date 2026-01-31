"""Continuous agent loop for real-time payment stream processing."""

import logging
import time
import signal
from typing import Optional
from dataclasses import dataclass

from payops_ai.orchestrator import AgentOrchestrator
from payops_ai.streaming.continuous_generator import ContinuousPaymentGenerator
from payops_ai.streaming.feedback_controller import FeedbackController
from payops_ai.streaming.drift_engine import StochasticDriftEngine

logger = logging.getLogger(__name__)


@dataclass
class LoopConfig:
    """Configuration for continuous agent loop."""
    cycle_interval: float = 15.0  # seconds between agent cycles
    loop_rate: float = 10.0       # Hz for main loop
    max_duration: Optional[float] = None  # seconds (None = infinite)
    checkpoint_cycles: Optional[int] = None  # pause after N cycles for user input


class ContinuousAgentLoop:
    """Main loop for continuous agent operation with streaming data.
    
    Coordinates:
    - Continuous transaction generation with stochastic drift
    - Agent cycle execution at regular intervals
    - Feedback from agent decisions to generation parameters
    - Graceful shutdown handling
    """
    
    def __init__(self, 
                 orchestrator: AgentOrchestrator,
                 drift_engine: StochasticDriftEngine,
                 generator: ContinuousPaymentGenerator,
                 feedback: FeedbackController,
                 config: LoopConfig):
        """Initialize continuous agent loop.
        
        Args:
            orchestrator: Agent orchestrator for decision-making
            drift_engine: Stochastic drift engine for parameter evolution
            generator: Continuous payment generator
            feedback: Feedback controller for interventions
            config: Loop configuration
        """
        self.orchestrator = orchestrator
        self.drift_engine = drift_engine
        self.generator = generator
        self.feedback = feedback
        self.config = config
        
        self.running = False
        self.cycle_count = 0
        self.total_transactions = 0
        
        # Setup signal handlers for graceful shutdown
        signal.signal(signal.SIGINT, self._handle_shutdown)
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        
        logger.info(f"Initialized ContinuousAgentLoop: cycle_interval={config.cycle_interval}s, "
                   f"loop_rate={config.loop_rate}Hz")
    
    def _handle_shutdown(self, signum, frame):
        """Handle graceful shutdown on signal.
        
        Args:
            signum: Signal number
            frame: Current stack frame
        """
        logger.info(f"Received signal {signum}, initiating graceful shutdown...")
        self.running = False
    
    def run(self) -> None:
        """Run continuous loop until stopped or duration limit reached."""
        self.running = True
        start_time = time.time()
        last_cycle_time = start_time
        last_log_time = start_time
        
        logger.info("="*80)
        logger.info("Starting Continuous Agent Loop")
        logger.info("="*80)
        logger.info(f"Cycle interval: {self.config.cycle_interval}s")
        logger.info(f"Transaction rate: {self.generator.transaction_rate} txns/s")
        logger.info(f"Issuers: {', '.join(self.drift_engine.issuers.keys())}")
        logger.info("="*80)
        
        loop_sleep = 1.0 / self.config.loop_rate
        
        while self.running:
            current_time = time.time()
            elapsed = current_time - start_time
            dt = current_time - last_cycle_time
            
            try:
                # Update drift engine
                self.drift_engine.update(dt, current_time)
                
                # Generate new transactions
                new_txns = self.generator.generate_next_batch(dt)
                self.total_transactions += len(new_txns)
                
                # Add to observation stream
                if new_txns:
                    self.orchestrator.stream.add_transaction_batch(new_txns)
                
                # Run agent cycle if interval elapsed
                if dt >= self.config.cycle_interval:
                    self.cycle_count += 1
                    logger.info(f"\n{'='*80}")
                    logger.info(f"CYCLE {self.cycle_count} - Elapsed: {elapsed:.1f}s")
                    logger.info(f"{'='*80}")
                    
                    # Log current issuer states
                    for issuer_name, state in self.drift_engine.get_all_issuers().items():
                        logger.info(f"{issuer_name}: success={state.success_rate:.2%}, "
                                   f"latency={state.latency_ms:.0f}ms, retry={state.retry_prob:.2%}")
                    
                    # Execute agent cycle
                    decision, explanation = self.orchestrator.execute_cycle()
                    
                    # Apply intervention if decided
                    if decision.should_act and decision.selected_option:
                        self.feedback.apply_intervention(decision.selected_option)
                        logger.info(f"Applied intervention: {decision.selected_option.type.value} "
                                   f"on {decision.selected_option.target}")
                    
                    # Log active interventions
                    if self.feedback.get_active_count() > 0:
                        logger.info(f"\n{self.feedback.get_status_summary(current_time)}")
                    
                    last_cycle_time = current_time
                    
                    # Check for checkpoint
                    if self.config.checkpoint_cycles and self.cycle_count >= self.config.checkpoint_cycles:
                        if not self._handle_checkpoint(elapsed):
                            logger.info("User chose to end simulation")
                            break
                
                # Update feedback controller (expire interventions)
                self.feedback.update(current_time)
                
                # Periodic status log (every 60 seconds)
                if current_time - last_log_time >= 60.0:
                    self._log_status(elapsed)
                    last_log_time = current_time
                
                # Check duration limit
                if self.config.max_duration and elapsed >= self.config.max_duration:
                    logger.info(f"Reached duration limit of {self.config.max_duration}s")
                    break
                
            except KeyboardInterrupt:
                logger.info("Keyboard interrupt received")
                break
            except Exception as e:
                logger.error(f"Error in loop iteration: {e}", exc_info=True)
                # Continue running despite errors
            
            # Sleep to control loop rate
            time.sleep(loop_sleep)
        
        # Shutdown
        self._shutdown()
    
    def _log_status(self, elapsed: float) -> None:
        """Log periodic status update.
        
        Args:
            elapsed: Elapsed time since start
        """
        logger.info(f"\n{'='*80}")
        logger.info(f"STATUS UPDATE - Elapsed: {elapsed:.1f}s")
        logger.info(f"{'='*80}")
        logger.info(f"Cycles completed: {self.cycle_count}")
        logger.info(f"Total transactions: {self.total_transactions}")
        logger.info(f"Buffer size: {self.generator.get_buffer_size()}")
        logger.info(f"Active interventions: {self.feedback.get_active_count()}")
        
        # Log issuer states
        logger.info("\nIssuer States:")
        for issuer_name, state in self.drift_engine.get_all_issuers().items():
            logger.info(f"  {issuer_name}: success={state.success_rate:.2%}, "
                       f"latency={state.latency_ms:.0f}ms, retry={state.retry_prob:.2%}")
        
        logger.info(f"{'='*80}\n")
    
    def _handle_checkpoint(self, elapsed: float) -> bool:
        """Handle checkpoint - show results and ask user to continue or end.
        
        Args:
            elapsed: Elapsed time since start
            
        Returns:
            True to continue, False to end
        """
        print("\n" + "="*80)
        print(f"CHECKPOINT REACHED - {self.cycle_count} CYCLES COMPLETED")
        print("="*80)
        print(f"\nElapsed Time: {elapsed:.1f}s ({elapsed/60:.1f} minutes)")
        print(f"Total Cycles: {self.cycle_count}")
        print(f"Total Transactions: {self.total_transactions:,}")
        print(f"Avg Transactions/Cycle: {self.total_transactions/self.cycle_count:.0f}")
        print(f"Buffer Size: {self.generator.get_buffer_size()}")
        print(f"Active Interventions: {self.feedback.get_active_count()}")
        
        # Show issuer states
        print("\nIssuer Health Summary:")
        print("-" * 80)
        for issuer_name, state in self.drift_engine.get_all_issuers().items():
            status = "✓ HEALTHY" if state.success_rate >= 0.9 else "⚠ DEGRADED" if state.success_rate >= 0.7 else "✗ CRITICAL"
            print(f"  {issuer_name:8s}: {status:12s} | Success: {state.success_rate:6.2%} | "
                  f"Latency: {state.latency_ms:5.0f}ms | Retry: {state.retry_prob:5.2%}")
        
        # Show agent performance
        print("\nAgent Performance:")
        print("-" * 80)
        
        # Get recent patterns from orchestrator
        if hasattr(self.orchestrator, 'stream') and hasattr(self.orchestrator.stream, 'get_recent_transactions'):
            recent_txns = self.orchestrator.stream.get_recent_transactions(300000)  # Last 5 minutes
            if recent_txns:
                from payops_ai.models.transaction import Outcome
                success_count = sum(1 for t in recent_txns if t.outcome == Outcome.SUCCESS)
                success_rate = success_count / len(recent_txns)
                print(f"  Recent Success Rate: {success_rate:.2%} ({success_count}/{len(recent_txns)} transactions)")
        
        print(f"  Total Interventions Applied: {self.feedback.get_active_count()}")
        print(f"  Patterns Detected: (check logs for details)")
        
        print("\n" + "="*80)
        print("OPTIONS:")
        print("  [C] Continue for another 15 cycles")
        print("  [E] End simulation and show final results")
        print("="*80)
        
        # Get user input
        while True:
            try:
                choice = input("\nYour choice (C/E): ").strip().upper()
                if choice in ['C', 'CONTINUE']:
                    print("\nContinuing simulation for another 15 cycles...")
                    self.config.checkpoint_cycles = self.cycle_count + 15
                    return True
                elif choice in ['E', 'END']:
                    return False
                else:
                    print("Invalid choice. Please enter C (continue) or E (end).")
            except (EOFError, KeyboardInterrupt):
                print("\nEnding simulation...")
                return False
    
    def _shutdown(self) -> None:
        """Perform graceful shutdown."""
        logger.info("\n" + "="*80)
        logger.info("SHUTTING DOWN")
        logger.info("="*80)
        logger.info(f"Total cycles: {self.cycle_count}")
        logger.info(f"Total transactions: {self.total_transactions}")
        logger.info(f"Final buffer size: {self.generator.get_buffer_size()}")
        
        # Log final issuer states
        logger.info("\nFinal Issuer States:")
        for issuer_name, state in self.drift_engine.get_all_issuers().items():
            logger.info(f"  {issuer_name}: success={state.success_rate:.2%}, "
                       f"latency={state.latency_ms:.0f}ms, retry={state.retry_prob:.2%}")
        
        logger.info("="*80)
        logger.info("Continuous Agent Loop stopped gracefully")
    
    def stop(self) -> None:
        """Stop the loop (can be called from another thread)."""
        logger.info("Stop requested")
        self.running = False
