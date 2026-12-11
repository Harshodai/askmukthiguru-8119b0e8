export type Json =
  | string
  | number
  | boolean
  | null
  | { [key: string]: Json | undefined }
  | Json[]

export type Database = {
  // Allows to automatically instantiate createClient with right options
  // instead of createClient<Database, { PostgrestVersion: 'XX' }>(URL, KEY)
  __InternalSupabase: {
    PostgrestVersion: "17.1"
  }
  public: {
    Tables: {
      alert_events: {
        Row: {
          fired_at: string | null
          id: string
          resolved_at: string | null
          rule_id: string | null
          rule_name: string | null
          value: number | null
        }
        ComputedFields: never
        Insert: {
          fired_at?: string | null
          id?: string
          resolved_at?: string | null
          rule_id?: string | null
          rule_name?: string | null
          value?: number | null
        }
        Update: {
          fired_at?: string | null
          id?: string
          resolved_at?: string | null
          rule_id?: string | null
          rule_name?: string | null
          value?: number | null
        }
        Relationships: [
          {
            foreignKeyName: "alert_events_rule_id_fkey"
            columns: ["rule_id"]
            isOneToOne: false
            referencedRelation: "alert_rules"
            referencedColumns: ["id"]
          },
        ]
      }
      alert_rules: {
        Row: {
          active: boolean | null
          channel: string | null
          comparator: string | null
          id: string
          metric: string | null
          name: string | null
          target: string | null
          threshold: number | null
          window_minutes: number | null
        }
        ComputedFields: never
        Insert: {
          active?: boolean | null
          channel?: string | null
          comparator?: string | null
          id?: string
          metric?: string | null
          name?: string | null
          target?: string | null
          threshold?: number | null
          window_minutes?: number | null
        }
        Update: {
          active?: boolean | null
          channel?: string | null
          comparator?: string | null
          id?: string
          metric?: string | null
          name?: string | null
          target?: string | null
          threshold?: number | null
          window_minutes?: number | null
        }
        Relationships: []
      }
      annotations: {
        Row: {
          created_at: string | null
          id: string
          label: string | null
          notes: string | null
          promoted_to_golden: boolean | null
          response_id: string | null
          reviewer_id: string | null
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          id?: string
          label?: string | null
          notes?: string | null
          promoted_to_golden?: boolean | null
          response_id?: string | null
          reviewer_id?: string | null
        }
        Update: {
          created_at?: string | null
          id?: string
          label?: string | null
          notes?: string | null
          promoted_to_golden?: boolean | null
          response_id?: string | null
          reviewer_id?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "annotations_response_id_fkey"
            columns: ["response_id"]
            isOneToOne: false
            referencedRelation: "chat_responses"
            referencedColumns: ["id"]
          },
        ]
      }
      app_logs: {
        Row: {
          context: Json | null
          created_at: string | null
          id: number
          level: string | null
          message: string | null
          request_id: string | null
        }
        ComputedFields: never
        Insert: {
          context?: Json | null
          created_at?: string | null
          id?: number
          level?: string | null
          message?: string | null
          request_id?: string | null
        }
        Update: {
          context?: Json | null
          created_at?: string | null
          id?: number
          level?: string | null
          message?: string | null
          request_id?: string | null
        }
        Relationships: []
      }
      app_settings: {
        Row: {
          key: string
          updated_at: string
          value: NonNullable<Json>
        }
        ComputedFields: never
        Insert: {
          key: string
          updated_at?: string
          value: NonNullable<Json>
        }
        Update: {
          key?: string
          updated_at?: string
          value?: NonNullable<Json>
        }
        Relationships: []
      }
      assistant_access: {
        Row: {
          assistant_id: string
          created_at: string
          granted_via: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          assistant_id: string
          created_at?: string
          granted_via?: string
          user_id: string
        }
        Update: {
          assistant_id?: string
          created_at?: string
          granted_via?: string
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "assistant_access_assistant_id_fkey"
            columns: ["assistant_id"]
            isOneToOne: false
            referencedRelation: "assistants"
            referencedColumns: ["id"]
          },
        ]
      }
      assistant_configurations: {
        Row: {
          created_at: string | null
          guru_id: string | null
          id: string
          is_default: boolean | null
          knowledge_tags: string[] | null
          name: string
          slug: string
          system_prompt: string | null
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          guru_id?: string | null
          id?: string
          is_default?: boolean | null
          knowledge_tags?: string[] | null
          name: string
          slug: string
          system_prompt?: string | null
        }
        Update: {
          created_at?: string | null
          guru_id?: string | null
          id?: string
          is_default?: boolean | null
          knowledge_tags?: string[] | null
          name?: string
          slug?: string
          system_prompt?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "assistant_configurations_guru_id_fkey"
            columns: ["guru_id"]
            isOneToOne: false
            referencedRelation: "gurus"
            referencedColumns: ["id"]
          },
        ]
      }
      assistant_doctrines: {
        Row: {
          assistant_slug: string
          canonical_terms: string[] | null
          created_at: string | null
          id: string
          synonyms_json: Json | null
        }
        ComputedFields: never
        Insert: {
          assistant_slug: string
          canonical_terms?: string[] | null
          created_at?: string | null
          id?: string
          synonyms_json?: Json | null
        }
        Update: {
          assistant_slug?: string
          canonical_terms?: string[] | null
          created_at?: string | null
          id?: string
          synonyms_json?: Json | null
        }
        Relationships: []
      }
      assistant_scope_metadata: {
        Row: {
          assistant_id: string
          assistant_scope_version: string
          corpus_id: string
          created_at: string
          graph_namespace: string | null
          ingestion_source_filter: NonNullable<Json>
          knowledge_tags: string[]
          rights_status: string
          rollout_enabled: boolean
          source_release_id: string | null
          teacher_id: string | null
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          assistant_id: string
          assistant_scope_version?: string
          corpus_id?: string
          created_at?: string
          graph_namespace?: string | null
          ingestion_source_filter?: NonNullable<Json>
          knowledge_tags?: string[]
          rights_status?: string
          rollout_enabled?: boolean
          source_release_id?: string | null
          teacher_id?: string | null
          updated_at?: string
        }
        Update: {
          assistant_id?: string
          assistant_scope_version?: string
          corpus_id?: string
          created_at?: string
          graph_namespace?: string | null
          ingestion_source_filter?: NonNullable<Json>
          knowledge_tags?: string[]
          rights_status?: string
          rollout_enabled?: boolean
          source_release_id?: string | null
          teacher_id?: string | null
          updated_at?: string
        }
        Relationships: [
          {
            foreignKeyName: "assistant_scope_metadata_assistant_id_fkey"
            columns: ["assistant_id"]
            isOneToOne: true
            referencedRelation: "assistants"
            referencedColumns: ["id"]
          },
        ]
      }
      assistants: {
        Row: {
          avatar_url: string | null
          created_at: string
          created_by: string | null
          description: string
          id: string
          invite_code: string | null
          knowledge_tags: string[]
          name: string
          slug: string
          starter_questions: NonNullable<Json>
          system_prompt: string
          updated_at: string
          visibility: Database["public"]["Enums"]["assistant_visibility"]
        }
        ComputedFields: never
        Insert: {
          avatar_url?: string | null
          created_at?: string
          created_by?: string | null
          description?: string
          id?: string
          invite_code?: string | null
          knowledge_tags?: string[]
          name: string
          slug: string
          starter_questions?: NonNullable<Json>
          system_prompt?: string
          updated_at?: string
          visibility?: Database["public"]["Enums"]["assistant_visibility"]
        }
        Update: {
          avatar_url?: string | null
          created_at?: string
          created_by?: string | null
          description?: string
          id?: string
          invite_code?: string | null
          knowledge_tags?: string[]
          name?: string
          slug?: string
          starter_questions?: NonNullable<Json>
          system_prompt?: string
          updated_at?: string
          visibility?: Database["public"]["Enums"]["assistant_visibility"]
        }
        Relationships: []
      }
      cancellations: {
        Row: {
          completed_deletion: string | null
          created_at: string | null
          data_retention: string | null
          id: string
          reactivated_at: string | null
          reason: string | null
          scheduled_deletion: string | null
          status: string
          user_id: string | null
          win_back_emails_sent: Json | null
        }
        ComputedFields: never
        Insert: {
          completed_deletion?: string | null
          created_at?: string | null
          data_retention?: string | null
          id?: string
          reactivated_at?: string | null
          reason?: string | null
          scheduled_deletion?: string | null
          status: string
          user_id?: string | null
          win_back_emails_sent?: Json | null
        }
        Update: {
          completed_deletion?: string | null
          created_at?: string | null
          data_retention?: string | null
          id?: string
          reactivated_at?: string | null
          reason?: string | null
          scheduled_deletion?: string | null
          status?: string
          user_id?: string | null
          win_back_emails_sent?: Json | null
        }
        Relationships: []
      }
      canonical_evidence: {
        Row: {
          canonical_uri: string
          chapter: string | null
          chunker_version: string
          content_hash: string
          created_at: string
          end_time_ms: number | null
          evidence_id: string
          ingestion_model_version: string
          language: string
          normalized_text: string
          original_text: string
          page_number: number | null
          pdf_extraction_provenance: Json | null
          pdf_page_text_sha256: string | null
          provenance: NonNullable<Json>
          release_checksum: string | null
          release_id: string | null
          rights_status: string
          segment_version: string
          source_id: string
          source_title: string
          source_type: string
          source_version: string
          speaker_verified: boolean
          start_time_ms: number | null
          teacher_id: string | null
          tenant_id: string | null
          transcript_version: string
          transcription_confidence: number | null
          verification_status: string
        }
        ComputedFields: never
        Insert: {
          canonical_uri?: string
          chapter?: string | null
          chunker_version?: string
          content_hash: string
          created_at?: string
          end_time_ms?: number | null
          evidence_id: string
          ingestion_model_version?: string
          language?: string
          normalized_text?: string
          original_text: string
          page_number?: number | null
          pdf_extraction_provenance?: Json | null
          pdf_page_text_sha256?: string | null
          provenance?: NonNullable<Json>
          release_checksum?: string | null
          release_id?: string | null
          rights_status?: string
          segment_version?: string
          source_id: string
          source_title?: string
          source_type: string
          source_version?: string
          speaker_verified?: boolean
          start_time_ms?: number | null
          teacher_id?: string | null
          tenant_id?: string | null
          transcript_version?: string
          transcription_confidence?: number | null
          verification_status?: string
        }
        Update: {
          canonical_uri?: string
          chapter?: string | null
          chunker_version?: string
          content_hash?: string
          created_at?: string
          end_time_ms?: number | null
          evidence_id?: string
          ingestion_model_version?: string
          language?: string
          normalized_text?: string
          original_text?: string
          page_number?: number | null
          pdf_extraction_provenance?: Json | null
          pdf_page_text_sha256?: string | null
          provenance?: NonNullable<Json>
          release_checksum?: string | null
          release_id?: string | null
          rights_status?: string
          segment_version?: string
          source_id?: string
          source_title?: string
          source_type?: string
          source_version?: string
          speaker_verified?: boolean
          start_time_ms?: number | null
          teacher_id?: string | null
          tenant_id?: string | null
          transcript_version?: string
          transcription_confidence?: number | null
          verification_status?: string
        }
        Relationships: [
          {
            foreignKeyName: "canonical_evidence_release_id_fkey"
            columns: ["release_id"]
            isOneToOne: false
            referencedRelation: "source_releases"
            referencedColumns: ["id"]
          },
        ]
      }
      canonical_memories: {
        Row: {
          confidence: number | null
          created_at: string | null
          embedding_id: string | null
          evidence_count: number | null
          expires_at: string | null
          extraction_method: string
          fact_key: string | null
          id: string
          importance: number | null
          last_confirmed_at: string | null
          last_used_at: string | null
          memory_type: string
          metadata: Json | null
          normalized_statement: string | null
          sensitivity: string | null
          source_conversation_id: string | null
          source_message_id: string | null
          source_turn_index: number | null
          statement: string
          status: string
          tenant_id: string
          updated_at: string | null
          user_id: string
          valid_from: string | null
          valid_to: string | null
          version: number | null
        }
        ComputedFields: never
        Insert: {
          confidence?: number | null
          created_at?: string | null
          embedding_id?: string | null
          evidence_count?: number | null
          expires_at?: string | null
          extraction_method?: string
          fact_key?: string | null
          id?: string
          importance?: number | null
          last_confirmed_at?: string | null
          last_used_at?: string | null
          memory_type: string
          metadata?: Json | null
          normalized_statement?: string | null
          sensitivity?: string | null
          source_conversation_id?: string | null
          source_message_id?: string | null
          source_turn_index?: number | null
          statement: string
          status?: string
          tenant_id?: string
          updated_at?: string | null
          user_id: string
          valid_from?: string | null
          valid_to?: string | null
          version?: number | null
        }
        Update: {
          confidence?: number | null
          created_at?: string | null
          embedding_id?: string | null
          evidence_count?: number | null
          expires_at?: string | null
          extraction_method?: string
          fact_key?: string | null
          id?: string
          importance?: number | null
          last_confirmed_at?: string | null
          last_used_at?: string | null
          memory_type?: string
          metadata?: Json | null
          normalized_statement?: string | null
          sensitivity?: string | null
          source_conversation_id?: string | null
          source_message_id?: string | null
          source_turn_index?: number | null
          statement?: string
          status?: string
          tenant_id?: string
          updated_at?: string | null
          user_id?: string
          valid_from?: string | null
          valid_to?: string | null
          version?: number | null
        }
        Relationships: []
      }
      canonical_memory_compaction_snapshots: {
        Row: {
          created_at: string
          id: string
          memories_json: NonNullable<Json>
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: string
          memories_json: NonNullable<Json>
          tenant_id?: string
          user_id: string
        }
        Update: {
          created_at?: string
          id?: string
          memories_json?: NonNullable<Json>
          tenant_id?: string
          user_id?: string
        }
        Relationships: []
      }
      canonical_memory_events: {
        Row: {
          actor: string
          created_at: string
          event_type: string
          id: string
          memory_id: string | null
          metadata: Json | null
          new_version: number | null
          old_version: number | null
          reason: string | null
          tenant_id: string | null
          user_id: string
        }
        ComputedFields: never
        Insert: {
          actor?: string
          created_at?: string
          event_type: string
          id?: string
          memory_id?: string | null
          metadata?: Json | null
          new_version?: number | null
          old_version?: number | null
          reason?: string | null
          tenant_id?: string | null
          user_id: string
        }
        Update: {
          actor?: string
          created_at?: string
          event_type?: string
          id?: string
          memory_id?: string | null
          metadata?: Json | null
          new_version?: number | null
          old_version?: number | null
          reason?: string | null
          tenant_id?: string | null
          user_id?: string
        }
        Relationships: []
      }
      chat_messages: {
        Row: {
          citations: string[] | null
          confidence_score: number | null
          content: string
          conversation_id: string
          created_at: string
          id: string
          role: string
        }
        ComputedFields: never
        Insert: {
          citations?: string[] | null
          confidence_score?: number | null
          content: string
          conversation_id: string
          created_at?: string
          id?: string
          role: string
        }
        Update: {
          citations?: string[] | null
          confidence_score?: number | null
          content?: string
          conversation_id?: string
          created_at?: string
          id?: string
          role?: string
        }
        Relationships: [
          {
            foreignKeyName: "chat_messages_conversation_id_fkey"
            columns: ["conversation_id"]
            isOneToOne: false
            referencedRelation: "conversations"
            referencedColumns: ["id"]
          },
        ]
      }
      chat_queries: {
        Row: {
          anon_user_id: string | null
          assistant_slug: string | null
          cache_hit: boolean | null
          completion_tokens: number | null
          cost_estimate: number | null
          created_at: string | null
          id: string
          latency_ms: number | null
          model: string | null
          prompt_tokens: number | null
          prompt_version_id: string | null
          provider: string | null
          query_text: string
          route_decision: string | null
          session_id: string | null
          status: string | null
          tenant_id: string
          tokens_per_second: number | null
          ttft_ms: number | null
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          anon_user_id?: string | null
          assistant_slug?: string | null
          cache_hit?: boolean | null
          completion_tokens?: number | null
          cost_estimate?: number | null
          created_at?: string | null
          id?: string
          latency_ms?: number | null
          model?: string | null
          prompt_tokens?: number | null
          prompt_version_id?: string | null
          provider?: string | null
          query_text: string
          route_decision?: string | null
          session_id?: string | null
          status?: string | null
          tenant_id?: string
          tokens_per_second?: number | null
          ttft_ms?: number | null
          user_id?: string | null
        }
        Update: {
          anon_user_id?: string | null
          assistant_slug?: string | null
          cache_hit?: boolean | null
          completion_tokens?: number | null
          cost_estimate?: number | null
          created_at?: string | null
          id?: string
          latency_ms?: number | null
          model?: string | null
          prompt_tokens?: number | null
          prompt_version_id?: string | null
          provider?: string | null
          query_text?: string
          route_decision?: string | null
          session_id?: string | null
          status?: string | null
          tenant_id?: string
          tokens_per_second?: number | null
          ttft_ms?: number | null
          user_id?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "chat_queries_prompt_version_id_fkey"
            columns: ["prompt_version_id"]
            isOneToOne: false
            referencedRelation: "prompt_versions"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "chat_queries_session_id_fkey"
            columns: ["session_id"]
            isOneToOne: false
            referencedRelation: "chat_sessions"
            referencedColumns: ["id"]
          },
        ]
      }
      chat_responses: {
        Row: {
          answer_relevancy: number | null
          citations: Json | null
          citations_verified: boolean | null
          confidence: number | null
          context_precision: number | null
          context_recall: number | null
          created_at: string | null
          evaluation_trace: Json | null
          faithfulness: number | null
          hallucination_flag: boolean | null
          id: string
          judge_reasoning: string | null
          orphan_citations_stripped: boolean | null
          query_id: string | null
          response_text: string | null
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          answer_relevancy?: number | null
          citations?: Json | null
          citations_verified?: boolean | null
          confidence?: number | null
          context_precision?: number | null
          context_recall?: number | null
          created_at?: string | null
          evaluation_trace?: Json | null
          faithfulness?: number | null
          hallucination_flag?: boolean | null
          id?: string
          judge_reasoning?: string | null
          orphan_citations_stripped?: boolean | null
          query_id?: string | null
          response_text?: string | null
          tenant_id?: string
        }
        Update: {
          answer_relevancy?: number | null
          citations?: Json | null
          citations_verified?: boolean | null
          confidence?: number | null
          context_precision?: number | null
          context_recall?: number | null
          created_at?: string | null
          evaluation_trace?: Json | null
          faithfulness?: number | null
          hallucination_flag?: boolean | null
          id?: string
          judge_reasoning?: string | null
          orphan_citations_stripped?: boolean | null
          query_id?: string | null
          response_text?: string | null
          tenant_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "chat_responses_query_id_fkey"
            columns: ["query_id"]
            isOneToOne: false
            referencedRelation: "chat_queries"
            referencedColumns: ["id"]
          },
        ]
      }
      chat_sessions: {
        Row: {
          anon_user_id: string | null
          channel: string | null
          created_at: string
          id: string
          started_at: string | null
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          anon_user_id?: string | null
          channel?: string | null
          created_at?: string
          id?: string
          started_at?: string | null
          user_id?: string | null
        }
        Update: {
          anon_user_id?: string | null
          channel?: string | null
          created_at?: string
          id?: string
          started_at?: string | null
          user_id?: string | null
        }
        Relationships: []
      }
      conversation_memories: {
        Row: {
          emotional_arc: Json | null
          follow_up_suggestions: string[] | null
          key_insights: string[] | null
          messages: Json | null
          session_id: string
          started_at: number
          tenant_id: string
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          emotional_arc?: Json | null
          follow_up_suggestions?: string[] | null
          key_insights?: string[] | null
          messages?: Json | null
          session_id: string
          started_at: number
          tenant_id?: string
          user_id?: string | null
        }
        Update: {
          emotional_arc?: Json | null
          follow_up_suggestions?: string[] | null
          key_insights?: string[] | null
          messages?: Json | null
          session_id?: string
          started_at?: number
          tenant_id?: string
          user_id?: string | null
        }
        Relationships: []
      }
      conversations: {
        Row: {
          assistant_id: string | null
          created_at: string
          id: string
          preview: string | null
          retention_days: number
          summary: string | null
          tenant_id: string | null
          title: string | null
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          assistant_id?: string | null
          created_at?: string
          id?: string
          preview?: string | null
          retention_days?: number
          summary?: string | null
          tenant_id?: string | null
          title?: string | null
          updated_at?: string
          user_id: string
        }
        Update: {
          assistant_id?: string | null
          created_at?: string
          id?: string
          preview?: string | null
          retention_days?: number
          summary?: string | null
          tenant_id?: string | null
          title?: string | null
          updated_at?: string
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "conversations_assistant_id_fkey"
            columns: ["assistant_id"]
            isOneToOne: false
            referencedRelation: "assistants"
            referencedColumns: ["id"]
          },
        ]
      }
      corpus_gate_rejections: {
        Row: {
          chunk_index: number | null
          created_at: string | null
          gate_layer: string
          gate_reason: string | null
          gate_verdict: string | null
          id: string
          matched_span: string | null
          point_id: string | null
          reason: string
          source_end_time_ms: number | null
          source_start_time_ms: number | null
          source_url: string
        }
        ComputedFields: never
        Insert: {
          chunk_index?: number | null
          created_at?: string | null
          gate_layer: string
          gate_reason?: string | null
          gate_verdict?: string | null
          id?: string
          matched_span?: string | null
          point_id?: string | null
          reason: string
          source_end_time_ms?: number | null
          source_start_time_ms?: number | null
          source_url: string
        }
        Update: {
          chunk_index?: number | null
          created_at?: string | null
          gate_layer?: string
          gate_reason?: string | null
          gate_verdict?: string | null
          id?: string
          matched_span?: string | null
          point_id?: string | null
          reason?: string
          source_end_time_ms?: number | null
          source_start_time_ms?: number | null
          source_url?: string
        }
        Relationships: []
      }
      corpus_sources: {
        Row: {
          active_release_id: string | null
          corpus_id: string
          created_at: string | null
          last_checksum: string | null
          last_ingested_at: string
          source_identity: string
          source_url: string
          status: string
          updated_at: string | null
        }
        ComputedFields: never
        Insert: {
          active_release_id?: string | null
          corpus_id: string
          created_at?: string | null
          last_checksum?: string | null
          last_ingested_at?: string
          source_identity: string
          source_url: string
          status?: string
          updated_at?: string | null
        }
        Update: {
          active_release_id?: string | null
          corpus_id?: string
          created_at?: string | null
          last_checksum?: string | null
          last_ingested_at?: string
          source_identity?: string
          source_url?: string
          status?: string
          updated_at?: string | null
        }
        Relationships: []
      }
      corpus_sync_outbox: {
        Row: {
          created_at: string
          delivery_token: string | null
          event_type: string
          evidence_id: string | null
          id: number
          last_error: string | null
          lease_until: string | null
          payload: NonNullable<Json>
          processed_at: string | null
          release_id: string | null
          retry_count: number
          source_id: string
          status: string
          target_store: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          delivery_token?: string | null
          event_type: string
          evidence_id?: string | null
          id?: number
          last_error?: string | null
          lease_until?: string | null
          payload?: NonNullable<Json>
          processed_at?: string | null
          release_id?: string | null
          retry_count?: number
          source_id: string
          status?: string
          target_store: string
        }
        Update: {
          created_at?: string
          delivery_token?: string | null
          event_type?: string
          evidence_id?: string | null
          id?: number
          last_error?: string | null
          lease_until?: string | null
          payload?: NonNullable<Json>
          processed_at?: string | null
          release_id?: string | null
          retry_count?: number
          source_id?: string
          status?: string
          target_store?: string
        }
        Relationships: [
          {
            foreignKeyName: "corpus_sync_outbox_release_id_fkey"
            columns: ["release_id"]
            isOneToOne: false
            referencedRelation: "source_releases"
            referencedColumns: ["id"]
          },
        ]
      }
      corpus_takedowns: {
        Row: {
          created_at: string | null
          db_records_marked: number
          dry_run: boolean
          id: string
          metadata: Json | null
          qdrant_points_quarantined: number
          reason: string
          redis_keys_flushed: number
          source_identity: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          db_records_marked?: number
          dry_run?: boolean
          id?: string
          metadata?: Json | null
          qdrant_points_quarantined?: number
          reason: string
          redis_keys_flushed?: number
          source_identity: string
        }
        Update: {
          created_at?: string | null
          db_records_marked?: number
          dry_run?: boolean
          id?: string
          metadata?: Json | null
          qdrant_points_quarantined?: number
          reason?: string
          redis_keys_flushed?: number
          source_identity?: string
        }
        Relationships: []
      }
      daily_teachings: {
        Row: {
          caption: string | null
          created_at: string | null
          created_by: string | null
          expires_at: string | null
          id: string
          image_url: string
        }
        ComputedFields: never
        Insert: {
          caption?: string | null
          created_at?: string | null
          created_by?: string | null
          expires_at?: string | null
          id?: string
          image_url: string
        }
        Update: {
          caption?: string | null
          created_at?: string | null
          created_by?: string | null
          expires_at?: string | null
          id?: string
          image_url?: string
        }
        Relationships: []
      }
      doctrine_faqs: {
        Row: {
          answer: string
          citations: string | null
          created_at: string
          id: string
          is_active: boolean
          question: string
          sort_order: number
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          answer: string
          citations?: string | null
          created_at?: string
          id?: string
          is_active?: boolean
          question: string
          sort_order?: number
          updated_at?: string
        }
        Update: {
          answer?: string
          citations?: string | null
          created_at?: string
          id?: string
          is_active?: boolean
          question?: string
          sort_order?: number
          updated_at?: string
        }
        Relationships: []
      }
      editorial_approvals: {
        Row: {
          created_at: string
          decision: string
          id: string
          notes: string
          project_id: string
          reviewer_id: string
          script_id: string | null
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          decision: string
          id?: string
          notes?: string
          project_id: string
          reviewer_id: string
          script_id?: string | null
        }
        Update: {
          created_at?: string
          decision?: string
          id?: string
          notes?: string
          project_id?: string
          reviewer_id?: string
          script_id?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "editorial_approvals_project_id_fkey"
            columns: ["project_id"]
            isOneToOne: false
            referencedRelation: "editorial_projects"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "editorial_approvals_script_id_fkey"
            columns: ["script_id"]
            isOneToOne: false
            referencedRelation: "editorial_scripts"
            referencedColumns: ["id"]
          },
        ]
      }
      editorial_audit_log: {
        Row: {
          actor_id: string | null
          created_at: string
          detail: NonNullable<Json>
          event: string
          from_state: string | null
          id: number
          project_id: string
          to_state: string | null
        }
        ComputedFields: never
        Insert: {
          actor_id?: string | null
          created_at?: string
          detail?: NonNullable<Json>
          event: string
          from_state?: string | null
          id?: number
          project_id: string
          to_state?: string | null
        }
        Update: {
          actor_id?: string | null
          created_at?: string
          detail?: NonNullable<Json>
          event?: string
          from_state?: string | null
          id?: number
          project_id?: string
          to_state?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "editorial_audit_log_project_id_fkey"
            columns: ["project_id"]
            isOneToOne: false
            referencedRelation: "editorial_projects"
            referencedColumns: ["id"]
          },
        ]
      }
      editorial_dossiers: {
        Row: {
          concepts: NonNullable<Json>
          corpus_coverage: NonNullable<Json>
          created_at: string
          evidence_ids: NonNullable<Json>
          id: string
          project_id: string | null
          provenance_versions: NonNullable<Json>
          research_query: string
          underexplored_angles: NonNullable<Json>
        }
        ComputedFields: never
        Insert: {
          concepts?: NonNullable<Json>
          corpus_coverage?: NonNullable<Json>
          created_at?: string
          evidence_ids?: NonNullable<Json>
          id?: string
          project_id?: string | null
          provenance_versions?: NonNullable<Json>
          research_query: string
          underexplored_angles?: NonNullable<Json>
        }
        Update: {
          concepts?: NonNullable<Json>
          corpus_coverage?: NonNullable<Json>
          created_at?: string
          evidence_ids?: NonNullable<Json>
          id?: string
          project_id?: string | null
          provenance_versions?: NonNullable<Json>
          research_query?: string
          underexplored_angles?: NonNullable<Json>
        }
        Relationships: [
          {
            foreignKeyName: "editorial_dossiers_project_id_fkey"
            columns: ["project_id"]
            isOneToOne: false
            referencedRelation: "editorial_projects"
            referencedColumns: ["id"]
          },
        ]
      }
      editorial_media_assets: {
        Row: {
          asset_sha256: string
          byte_size: number
          preview_grant_ref: string | null
          release_id: string
          render_grant_ref: string | null
        }
        ComputedFields: never
        Insert: {
          asset_sha256: string
          byte_size: number
          preview_grant_ref?: string | null
          release_id: string
          render_grant_ref?: string | null
        }
        Update: {
          asset_sha256?: string
          byte_size?: number
          preview_grant_ref?: string | null
          release_id?: string
          render_grant_ref?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "editorial_media_assets_release_id_fkey"
            columns: ["release_id"]
            isOneToOne: true
            referencedRelation: "source_releases"
            referencedColumns: ["id"]
          },
        ]
      }
      editorial_media_job_events: {
        Row: {
          attempts: number
          failure_code: string | null
          from_state: string | null
          id: number
          job_id: string
          occurred_at: string
          project_id: string
          stage: string | null
          tenant_id: string
          to_state: string
        }
        ComputedFields: never
        Insert: {
          attempts: number
          failure_code?: string | null
          from_state?: string | null
          id?: never
          job_id: string
          occurred_at?: string
          project_id: string
          stage?: string | null
          tenant_id: string
          to_state: string
        }
        Update: {
          attempts?: number
          failure_code?: string | null
          from_state?: string | null
          id?: never
          job_id?: string
          occurred_at?: string
          project_id?: string
          stage?: string | null
          tenant_id?: string
          to_state?: string
        }
        Relationships: [
          {
            foreignKeyName: "editorial_media_job_events_job_id_fkey"
            columns: ["job_id"]
            isOneToOne: false
            referencedRelation: "editorial_media_jobs"
            referencedColumns: ["id"]
          },
        ]
      }
      editorial_media_job_segments: {
        Row: {
          asset_sha256: string
          byte_size: number
          end_time_ms: number
          evidence_id: string
          job_id: string
          position: number
          start_time_ms: number
        }
        ComputedFields: never
        Insert: {
          asset_sha256: string
          byte_size: number
          end_time_ms: number
          evidence_id: string
          job_id: string
          position: number
          start_time_ms: number
        }
        Update: {
          asset_sha256?: string
          byte_size?: number
          end_time_ms?: number
          evidence_id?: string
          job_id?: string
          position?: number
          start_time_ms?: number
        }
        Relationships: [
          {
            foreignKeyName: "editorial_media_job_segments_evidence_id_fkey"
            columns: ["evidence_id"]
            isOneToOne: false
            referencedRelation: "canonical_evidence"
            referencedColumns: ["evidence_id"]
          },
          {
            foreignKeyName: "editorial_media_job_segments_job_id_fkey"
            columns: ["job_id"]
            isOneToOne: false
            referencedRelation: "editorial_media_jobs"
            referencedColumns: ["id"]
          },
        ]
      }
      editorial_media_jobs: {
        Row: {
          artifact_sha256: string | null
          artifact_token: string | null
          asset_sha256: string
          attempts: number
          caption_cue_count: number | null
          caption_sha256: string | null
          caption_status: string | null
          corpus_id: string
          created_at: string
          delivery_token: string | null
          evidence_id: string | null
          failure_code: string | null
          id: string
          job_kind: string
          lease_until: string | null
          next_attempt_at: string
          project_id: string
          requested_by: string
          script_id: string
          segment_count: number
          sequence_digest: string | null
          stage: string
          state: string
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          artifact_sha256?: string | null
          artifact_token?: string | null
          asset_sha256: string
          attempts?: number
          caption_cue_count?: number | null
          caption_sha256?: string | null
          caption_status?: string | null
          corpus_id: string
          created_at?: string
          delivery_token?: string | null
          evidence_id?: string | null
          failure_code?: string | null
          id?: string
          job_kind?: string
          lease_until?: string | null
          next_attempt_at?: string
          project_id: string
          requested_by: string
          script_id: string
          segment_count?: number
          sequence_digest?: string | null
          stage?: string
          state?: string
          tenant_id: string
        }
        Update: {
          artifact_sha256?: string | null
          artifact_token?: string | null
          asset_sha256?: string
          attempts?: number
          caption_cue_count?: number | null
          caption_sha256?: string | null
          caption_status?: string | null
          corpus_id?: string
          created_at?: string
          delivery_token?: string | null
          evidence_id?: string | null
          failure_code?: string | null
          id?: string
          job_kind?: string
          lease_until?: string | null
          next_attempt_at?: string
          project_id?: string
          requested_by?: string
          script_id?: string
          segment_count?: number
          sequence_digest?: string | null
          stage?: string
          state?: string
          tenant_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "editorial_media_jobs_evidence_id_fkey"
            columns: ["evidence_id"]
            isOneToOne: false
            referencedRelation: "canonical_evidence"
            referencedColumns: ["evidence_id"]
          },
          {
            foreignKeyName: "editorial_media_jobs_project_id_fkey"
            columns: ["project_id"]
            isOneToOne: false
            referencedRelation: "editorial_projects"
            referencedColumns: ["id"]
          },
        ]
      }
      editorial_projects: {
        Row: {
          approved_at: string | null
          approved_by: string | null
          assigned_editor_id: string | null
          created_at: string
          id: string
          objective: string
          published_url: string | null
          snapshot: NonNullable<Json>
          status: string
          target_format: string
          tenant_id: string | null
          title: string
          topic: string
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          approved_at?: string | null
          approved_by?: string | null
          assigned_editor_id?: string | null
          created_at?: string
          id?: string
          objective?: string
          published_url?: string | null
          snapshot?: NonNullable<Json>
          status?: string
          target_format?: string
          tenant_id?: string | null
          title: string
          topic: string
          updated_at?: string
        }
        Update: {
          approved_at?: string | null
          approved_by?: string | null
          assigned_editor_id?: string | null
          created_at?: string
          id?: string
          objective?: string
          published_url?: string | null
          snapshot?: NonNullable<Json>
          status?: string
          target_format?: string
          tenant_id?: string | null
          title?: string
          topic?: string
          updated_at?: string
        }
        Relationships: []
      }
      editorial_scripts: {
        Row: {
          created_at: string
          id: string
          project_id: string
          sections: NonNullable<Json>
          validation_report: NonNullable<Json>
          validator_passed: boolean
          version: number
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: string
          project_id: string
          sections?: NonNullable<Json>
          validation_report?: NonNullable<Json>
          validator_passed?: boolean
          version?: number
        }
        Update: {
          created_at?: string
          id?: string
          project_id?: string
          sections?: NonNullable<Json>
          validation_report?: NonNullable<Json>
          validator_passed?: boolean
          version?: number
        }
        Relationships: [
          {
            foreignKeyName: "editorial_scripts_project_id_fkey"
            columns: ["project_id"]
            isOneToOne: false
            referencedRelation: "editorial_projects"
            referencedColumns: ["id"]
          },
        ]
      }
      eval_results: {
        Row: {
          answer_relevancy: number | null
          context_precision: number | null
          context_recall: number | null
          eval_run_id: string | null
          faithfulness: number | null
          golden_id: string | null
          id: string
          passed: boolean | null
          response_text: string | null
        }
        ComputedFields: never
        Insert: {
          answer_relevancy?: number | null
          context_precision?: number | null
          context_recall?: number | null
          eval_run_id?: string | null
          faithfulness?: number | null
          golden_id?: string | null
          id?: string
          passed?: boolean | null
          response_text?: string | null
        }
        Update: {
          answer_relevancy?: number | null
          context_precision?: number | null
          context_recall?: number | null
          eval_run_id?: string | null
          faithfulness?: number | null
          golden_id?: string | null
          id?: string
          passed?: boolean | null
          response_text?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "eval_results_eval_run_id_fkey"
            columns: ["eval_run_id"]
            isOneToOne: false
            referencedRelation: "eval_runs"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "eval_results_golden_id_fkey"
            columns: ["golden_id"]
            isOneToOne: false
            referencedRelation: "golden_questions"
            referencedColumns: ["id"]
          },
        ]
      }
      eval_runs: {
        Row: {
          finished_at: string | null
          id: string
          prompt_version_id: string | null
          started_at: string | null
          summary: Json | null
          triggered_by: string | null
        }
        ComputedFields: never
        Insert: {
          finished_at?: string | null
          id?: string
          prompt_version_id?: string | null
          started_at?: string | null
          summary?: Json | null
          triggered_by?: string | null
        }
        Update: {
          finished_at?: string | null
          id?: string
          prompt_version_id?: string | null
          started_at?: string | null
          summary?: Json | null
          triggered_by?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "eval_runs_prompt_version_id_fkey"
            columns: ["prompt_version_id"]
            isOneToOne: false
            referencedRelation: "prompt_versions"
            referencedColumns: ["id"]
          },
        ]
      }
      evidence_corrections: {
        Row: {
          approved: boolean
          corrected_by: string | null
          corrected_text: string
          correction_version: number
          created_at: string
          evidence_id: string
          id: string
          reason: string
        }
        ComputedFields: never
        Insert: {
          approved?: boolean
          corrected_by?: string | null
          corrected_text: string
          correction_version?: number
          created_at?: string
          evidence_id: string
          id?: string
          reason?: string
        }
        Update: {
          approved?: boolean
          corrected_by?: string | null
          corrected_text?: string
          correction_version?: number
          created_at?: string
          evidence_id?: string
          id?: string
          reason?: string
        }
        Relationships: [
          {
            foreignKeyName: "evidence_corrections_evidence_id_fkey"
            columns: ["evidence_id"]
            isOneToOne: false
            referencedRelation: "canonical_evidence"
            referencedColumns: ["evidence_id"]
          },
        ]
      }
      evidence_delivery_successor_links: {
        Row: {
          actor: string | null
          created_at: string
          dead_id: number
          successor_id: number
        }
        ComputedFields: never
        Insert: {
          actor?: string | null
          created_at?: string
          dead_id: number
          successor_id: number
        }
        Update: {
          actor?: string | null
          created_at?: string
          dead_id?: number
          successor_id?: number
        }
        Relationships: [
          {
            foreignKeyName: "evidence_delivery_successor_links_dead_id_fkey"
            columns: ["dead_id"]
            isOneToOne: false
            referencedRelation: "corpus_sync_outbox"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "evidence_delivery_successor_links_successor_id_fkey"
            columns: ["successor_id"]
            isOneToOne: true
            referencedRelation: "corpus_sync_outbox"
            referencedColumns: ["id"]
          },
        ]
      }
      evidence_delivery_supersessions: {
        Row: {
          actor: string
          created_at: string
          evidence_id: string | null
          id: number
          reason: string
          source_id: string
          successor_id: number
          superseded_error: string | null
          superseded_id: number
          target_store: string
        }
        ComputedFields: never
        Insert: {
          actor: string
          created_at?: string
          evidence_id?: string | null
          id?: number
          reason: string
          source_id: string
          successor_id: number
          superseded_error?: string | null
          superseded_id: number
          target_store: string
        }
        Update: {
          actor?: string
          created_at?: string
          evidence_id?: string | null
          id?: number
          reason?: string
          source_id?: string
          successor_id?: number
          superseded_error?: string | null
          superseded_id?: number
          target_store?: string
        }
        Relationships: [
          {
            foreignKeyName: "evidence_delivery_supersessions_successor_id_fkey"
            columns: ["successor_id"]
            isOneToOne: false
            referencedRelation: "corpus_sync_outbox"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "evidence_delivery_supersessions_superseded_id_fkey"
            columns: ["superseded_id"]
            isOneToOne: true
            referencedRelation: "corpus_sync_outbox"
            referencedColumns: ["id"]
          },
        ]
      }
      evidence_graph_reviews: {
        Row: {
          concept_id: string
          concept_name: string
          evidence_id: string
          review_ref: string
          review_status: string
          reviewed_at: string
          reviewer_id: string
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          concept_id: string
          concept_name: string
          evidence_id: string
          review_ref: string
          review_status: string
          reviewed_at?: string
          reviewer_id: string
          tenant_id: string
        }
        Update: {
          concept_id?: string
          concept_name?: string
          evidence_id?: string
          review_ref?: string
          review_status?: string
          reviewed_at?: string
          reviewer_id?: string
          tenant_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "evidence_graph_reviews_evidence_id_fkey"
            columns: ["evidence_id"]
            isOneToOne: false
            referencedRelation: "canonical_evidence"
            referencedColumns: ["evidence_id"]
          },
        ]
      }
      evidence_okf_projection: {
        Row: {
          embedding: number[]
          embedding_model: string | null
          evidence_id: string
          review_id: string
          revision_id: string
        }
        ComputedFields: never
        Insert: {
          embedding: number[]
          embedding_model?: string | null
          evidence_id: string
          review_id: string
          revision_id: string
        }
        Update: {
          embedding?: number[]
          embedding_model?: string | null
          evidence_id?: string
          review_id?: string
          revision_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "evidence_okf_projection_evidence_id_fkey"
            columns: ["evidence_id"]
            isOneToOne: false
            referencedRelation: "canonical_evidence"
            referencedColumns: ["evidence_id"]
          },
          {
            foreignKeyName: "evidence_okf_projection_review_id_fkey"
            columns: ["review_id"]
            isOneToOne: true
            referencedRelation: "evidence_okf_reviews"
            referencedColumns: ["review_id"]
          },
        ]
      }
      evidence_okf_reviews: {
        Row: {
          body: string
          concepts: string[]
          evidence_id: string
          review_id: string
          review_ref: string
          review_status: string
          reviewed_at: string
          reviewer_id: string
          revision_id: string
          tenant_id: string
          title: string
        }
        ComputedFields: never
        Insert: {
          body: string
          concepts?: string[]
          evidence_id: string
          review_id?: string
          review_ref: string
          review_status: string
          reviewed_at?: string
          reviewer_id: string
          revision_id?: string
          tenant_id: string
          title: string
        }
        Update: {
          body?: string
          concepts?: string[]
          evidence_id?: string
          review_id?: string
          review_ref?: string
          review_status?: string
          reviewed_at?: string
          reviewer_id?: string
          revision_id?: string
          tenant_id?: string
          title?: string
        }
        Relationships: [
          {
            foreignKeyName: "evidence_okf_reviews_evidence_id_fkey"
            columns: ["evidence_id"]
            isOneToOne: false
            referencedRelation: "canonical_evidence"
            referencedColumns: ["evidence_id"]
          },
        ]
      }
      evidence_speaker_reviews: {
        Row: {
          evidence_id: string
          evidence_ref: string
          reviewed_at: string
          reviewer_id: string
          teacher_id: string
          tenant_id: string | null
        }
        ComputedFields: never
        Insert: {
          evidence_id: string
          evidence_ref: string
          reviewed_at?: string
          reviewer_id: string
          teacher_id: string
          tenant_id?: string | null
        }
        Update: {
          evidence_id?: string
          evidence_ref?: string
          reviewed_at?: string
          reviewer_id?: string
          teacher_id?: string
          tenant_id?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "evidence_speaker_reviews_evidence_id_fkey"
            columns: ["evidence_id"]
            isOneToOne: true
            referencedRelation: "canonical_evidence"
            referencedColumns: ["evidence_id"]
          },
        ]
      }
      exit_surveys: {
        Row: {
          created_at: string | null
          details: string | null
          id: string
          reason: string
          responded_to: boolean | null
          response_type: string | null
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          details?: string | null
          id?: string
          reason: string
          responded_to?: boolean | null
          response_type?: string | null
          user_id?: string | null
        }
        Update: {
          created_at?: string | null
          details?: string | null
          id?: string
          reason?: string
          responded_to?: boolean | null
          response_type?: string | null
          user_id?: string | null
        }
        Relationships: []
      }
      facilitator_followups: {
        Row: {
          action: string
          completed_at: string | null
          created_at: string
          created_by: string
          due_date: string | null
          id: string
          organization_id: string | null
          project_id: string
          session_id: string
          status: string
          tenant_id: string
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          action: string
          completed_at?: string | null
          created_at?: string
          created_by: string
          due_date?: string | null
          id?: string
          organization_id?: string | null
          project_id: string
          session_id: string
          status?: string
          tenant_id: string
          updated_at?: string
        }
        Update: {
          action?: string
          completed_at?: string | null
          created_at?: string
          created_by?: string
          due_date?: string | null
          id?: string
          organization_id?: string | null
          project_id?: string
          session_id?: string
          status?: string
          tenant_id?: string
          updated_at?: string
        }
        Relationships: [
          {
            foreignKeyName: "facilitator_followups_organization_id_fkey"
            columns: ["organization_id"]
            isOneToOne: false
            referencedRelation: "organizations"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "facilitator_followups_project_id_tenant_id_fkey"
            columns: ["project_id", "tenant_id"]
            isOneToOne: false
            referencedRelation: "editorial_projects"
            referencedColumns: ["id", "tenant_id"]
          },
        ]
      }
      faculty_answer_labels: {
        Row: {
          answer_key: string | null
          created_at: string
          faithful: string
          helpful: number
          id: string
          message_id: string | null
          model: string | null
          note: string | null
          policy_id: string | null
          release_id: string | null
          request_id: string | null
          safe: boolean
          trace_id: string | null
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          answer_key?: never
          created_at?: string
          faithful: string
          helpful: number
          id?: string
          message_id?: string | null
          model?: string | null
          note?: string | null
          policy_id?: string | null
          release_id?: string | null
          request_id?: string | null
          safe: boolean
          trace_id?: string | null
          updated_at?: string
          user_id: string
        }
        Update: {
          answer_key?: never
          created_at?: string
          faithful?: string
          helpful?: number
          id?: string
          message_id?: string | null
          model?: string | null
          note?: string | null
          policy_id?: string | null
          release_id?: string | null
          request_id?: string | null
          safe?: boolean
          trace_id?: string | null
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      feedback_events: {
        Row: {
          answer_text: string | null
          comment: string | null
          created_at: string
          feedback_text: string | null
          id: string
          metadata_json: Json | null
          query_id: string | null
          query_text: string | null
          rating: number
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          answer_text?: string | null
          comment?: string | null
          created_at?: string
          feedback_text?: string | null
          id?: string
          metadata_json?: Json | null
          query_id?: string | null
          query_text?: string | null
          rating?: number
          user_id?: string | null
        }
        Update: {
          answer_text?: string | null
          comment?: string | null
          created_at?: string
          feedback_text?: string | null
          id?: string
          metadata_json?: Json | null
          query_id?: string | null
          query_text?: string | null
          rating?: number
          user_id?: string | null
        }
        Relationships: []
      }
      golden_questions: {
        Row: {
          active: boolean | null
          expected_answer: string | null
          expected_sources: string[] | null
          id: string
          question: string | null
          tags: string[] | null
        }
        ComputedFields: never
        Insert: {
          active?: boolean | null
          expected_answer?: string | null
          expected_sources?: string[] | null
          id?: string
          question?: string | null
          tags?: string[] | null
        }
        Update: {
          active?: boolean | null
          expected_answer?: string | null
          expected_sources?: string[] | null
          id?: string
          question?: string | null
          tags?: string[] | null
        }
        Relationships: []
      }
      governance_audit_ledger: {
        Row: {
          created_at: string
          id: number
          kind: string
          payload: NonNullable<Json>
          subject: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: never
          kind: string
          payload: NonNullable<Json>
          subject: string
        }
        Update: {
          created_at?: string
          id?: never
          kind?: string
          payload?: NonNullable<Json>
          subject?: string
        }
        Relationships: []
      }
      guru_core_memory: {
        Row: {
          content: string
          created_at: string
          id: string
          tenant_id: string
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          content: string
          created_at?: string
          id?: string
          tenant_id?: string
          updated_at?: string
          user_id?: string
        }
        Update: {
          content?: string
          created_at?: string
          id?: string
          tenant_id?: string
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      guru_memories: {
        Row: {
          claim: string | null
          confidence: number | null
          content: string
          created_at: string
          decay_score: number | null
          embedding: string
          fact_key: string | null
          id: string
          source: string
          source_conversation_id: string | null
          summary: string | null
          tenant_id: string
          updated_at: string
          user_id: string
          valid_from: string | null
          valid_to: string | null
        }
        ComputedFields: never
        Insert: {
          claim?: string | null
          confidence?: number | null
          content: string
          created_at?: string
          decay_score?: number | null
          embedding: string
          fact_key?: string | null
          id?: string
          source?: string
          source_conversation_id?: string | null
          summary?: string | null
          tenant_id?: string
          updated_at?: string
          user_id?: string
          valid_from?: string | null
          valid_to?: string | null
        }
        Update: {
          claim?: string | null
          confidence?: number | null
          content?: string
          created_at?: string
          decay_score?: number | null
          embedding?: string
          fact_key?: string | null
          id?: string
          source?: string
          source_conversation_id?: string | null
          summary?: string | null
          tenant_id?: string
          updated_at?: string
          user_id?: string
          valid_from?: string | null
          valid_to?: string | null
        }
        Relationships: []
      }
      guru_session_summaries: {
        Row: {
          created_at: string
          id: string
          session_id: string
          summary: string
          tenant_id: string
          updated_at: string
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: string
          session_id: string
          summary: string
          tenant_id?: string
          updated_at?: string
          user_id?: string | null
        }
        Update: {
          created_at?: string
          id?: string
          session_id?: string
          summary?: string
          tenant_id?: string
          updated_at?: string
          user_id?: string | null
        }
        Relationships: []
      }
      gurus: {
        Row: {
          avatar_url: string | null
          collection_name: string
          created_at: string | null
          description: string | null
          id: string
          is_active: boolean | null
          name: string
          slug: string
        }
        ComputedFields: never
        Insert: {
          avatar_url?: string | null
          collection_name: string
          created_at?: string | null
          description?: string | null
          id?: string
          is_active?: boolean | null
          name: string
          slug: string
        }
        Update: {
          avatar_url?: string | null
          collection_name?: string
          created_at?: string | null
          description?: string | null
          id?: string
          is_active?: boolean | null
          name?: string
          slug?: string
        }
        Relationships: []
      }
      ingest_jobs: {
        Row: {
          attempt: number | null
          chunks_indexed: number | null
          completed_at: string | null
          created_at: string | null
          error_message: string | null
          heartbeat_at: string | null
          id: string
          progress_pct: number | null
          source_identity: string | null
          source_type: string | null
          source_url: string
          started_at: string | null
          status: string | null
          updated_at: string | null
          worker_id: string | null
        }
        ComputedFields: never
        Insert: {
          attempt?: number | null
          chunks_indexed?: number | null
          completed_at?: string | null
          created_at?: string | null
          error_message?: string | null
          heartbeat_at?: string | null
          id?: string
          progress_pct?: number | null
          source_identity?: string | null
          source_type?: string | null
          source_url: string
          started_at?: string | null
          status?: string | null
          updated_at?: string | null
          worker_id?: string | null
        }
        Update: {
          attempt?: number | null
          chunks_indexed?: number | null
          completed_at?: string | null
          created_at?: string | null
          error_message?: string | null
          heartbeat_at?: string | null
          id?: string
          progress_pct?: number | null
          source_identity?: string | null
          source_type?: string | null
          source_url?: string
          started_at?: string | null
          status?: string | null
          updated_at?: string | null
          worker_id?: string | null
        }
        Relationships: []
      }
      ingestion_checkpoints: {
        Row: {
          chunk_id: string
          created_at: string | null
          metadata: Json | null
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          chunk_id: string
          created_at?: string | null
          metadata?: Json | null
          tenant_id?: string
        }
        Update: {
          chunk_id?: string
          created_at?: string | null
          metadata?: Json | null
          tenant_id?: string
        }
        Relationships: []
      }
      ingestion_runs: {
        Row: {
          chunks_added: number | null
          created_at: string | null
          duration_ms: number | null
          embedding_model: string | null
          error_log: string | null
          id: string
          source: string | null
          status: string | null
        }
        ComputedFields: never
        Insert: {
          chunks_added?: number | null
          created_at?: string | null
          duration_ms?: number | null
          embedding_model?: string | null
          error_log?: string | null
          id?: string
          source?: string | null
          status?: string | null
        }
        Update: {
          chunks_added?: number | null
          created_at?: string | null
          duration_ms?: number | null
          embedding_model?: string | null
          error_log?: string | null
          id?: string
          source?: string | null
          status?: string | null
        }
        Relationships: []
      }
      kb_chunks: {
        Row: {
          created_at: string
          embedding: string | null
          id: string
          ord: number
          source_id: string
          text: string
          token_count: number | null
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          embedding?: string | null
          id?: string
          ord?: number
          source_id: string
          text: string
          token_count?: number | null
        }
        Update: {
          created_at?: string
          embedding?: string | null
          id?: string
          ord?: number
          source_id?: string
          text?: string
          token_count?: number | null
        }
        Relationships: [
          {
            foreignKeyName: "kb_chunks_source_id_fkey"
            columns: ["source_id"]
            isOneToOne: false
            referencedRelation: "kb_sources"
            referencedColumns: ["id"]
          },
        ]
      }
      kb_sources: {
        Row: {
          chunk_count: number
          created_at: string
          created_by: string | null
          id: string
          kind: string
          metadata: NonNullable<Json>
          status: string
          title: string
          updated_at: string
          url: string | null
        }
        ComputedFields: never
        Insert: {
          chunk_count?: number
          created_at?: string
          created_by?: string | null
          id?: string
          kind?: string
          metadata?: NonNullable<Json>
          status?: string
          title: string
          updated_at?: string
          url?: string | null
        }
        Update: {
          chunk_count?: number
          created_at?: string
          created_by?: string | null
          id?: string
          kind?: string
          metadata?: NonNullable<Json>
          status?: string
          title?: string
          updated_at?: string
          url?: string | null
        }
        Relationships: []
      }
      launch_email_deliveries: {
        Row: {
          attempts: number
          created_at: string
          last_error: string | null
          locked_at: string | null
          next_attempt_at: string
          provider_message_id: string | null
          state: string
          subscriber_id: string
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          attempts?: number
          created_at?: string
          last_error?: string | null
          locked_at?: string | null
          next_attempt_at?: string
          provider_message_id?: string | null
          state?: string
          subscriber_id: string
          updated_at?: string
        }
        Update: {
          attempts?: number
          created_at?: string
          last_error?: string | null
          locked_at?: string | null
          next_attempt_at?: string
          provider_message_id?: string | null
          state?: string
          subscriber_id?: string
          updated_at?: string
        }
        Relationships: [
          {
            foreignKeyName: "launch_email_deliveries_subscriber_id_fkey"
            columns: ["subscriber_id"]
            isOneToOne: true
            referencedRelation: "waitlist_entries"
            referencedColumns: ["id"]
          },
        ]
      }
      launch_signup_throttle: {
        Row: {
          bucket: string
          created_at: string
          id: number
        }
        ComputedFields: never
        Insert: {
          bucket: string
          created_at?: string
          id?: never
        }
        Update: {
          bucket?: string
          created_at?: string
          id?: never
        }
        Relationships: []
      }
      learning_path_progress: {
        Row: {
          consent_receipt_id: string
          created_at: string
          event_sequence: number
          event_type: string
          evidence_id: string
          id: string
          revision_id: string
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          consent_receipt_id: string
          created_at?: string
          event_sequence?: never
          event_type: string
          evidence_id: string
          id?: string
          revision_id: string
          tenant_id: string
          user_id: string
        }
        Update: {
          consent_receipt_id?: string
          created_at?: string
          event_sequence?: never
          event_type?: string
          evidence_id?: string
          id?: string
          revision_id?: string
          tenant_id?: string
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "learning_path_progress_consent_receipt_id_user_id_tenant_i_fkey"
            columns: ["consent_receipt_id", "user_id", "tenant_id"]
            isOneToOne: false
            referencedRelation: "memory_consent_receipts"
            referencedColumns: ["id", "user_id", "tenant_id"]
          },
          {
            foreignKeyName: "learning_path_progress_revision_id_tenant_id_fkey"
            columns: ["revision_id", "tenant_id"]
            isOneToOne: false
            referencedRelation: "learning_path_revisions"
            referencedColumns: ["revision_id", "tenant_id"]
          },
        ]
      }
      learning_path_reviews: {
        Row: {
          created_at: string
          decision: string
          reviewer_id: string
          revision_id: string
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          decision: string
          reviewer_id: string
          revision_id: string
          tenant_id: string
        }
        Update: {
          created_at?: string
          decision?: string
          reviewer_id?: string
          revision_id?: string
          tenant_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "learning_path_reviews_revision_id_tenant_id_fkey"
            columns: ["revision_id", "tenant_id"]
            isOneToOne: false
            referencedRelation: "learning_path_revisions"
            referencedColumns: ["revision_id", "tenant_id"]
          },
        ]
      }
      learning_path_revisions: {
        Row: {
          author_id: string
          corpus_id: string
          created_at: string
          evidence_ids: NonNullable<Json>
          objectives: Json | null
          prerequisites: NonNullable<Json>
          revision_id: string
          session_minutes: number | null
          sessions_per_week: number | null
          tenant_id: string
          title: string
        }
        ComputedFields: never
        Insert: {
          author_id: string
          corpus_id: string
          created_at?: string
          evidence_ids: NonNullable<Json>
          objectives?: Json | null
          prerequisites: NonNullable<Json>
          revision_id: string
          session_minutes?: number | null
          sessions_per_week?: number | null
          tenant_id: string
          title: string
        }
        Update: {
          author_id?: string
          corpus_id?: string
          created_at?: string
          evidence_ids?: NonNullable<Json>
          objectives?: Json | null
          prerequisites?: NonNullable<Json>
          revision_id?: string
          session_minutes?: number | null
          sessions_per_week?: number | null
          tenant_id?: string
          title?: string
        }
        Relationships: []
      }
      meditation_sessions: {
        Row: {
          breath_cycles: number | null
          completed: boolean | null
          completed_at: string | null
          created_at: string | null
          duration_seconds: number | null
          id: string
          started_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          breath_cycles?: number | null
          completed?: boolean | null
          completed_at?: string | null
          created_at?: string | null
          duration_seconds?: number | null
          id?: string
          started_at?: string
          user_id: string
        }
        Update: {
          breath_cycles?: number | null
          completed?: boolean | null
          completed_at?: string | null
          created_at?: string | null
          duration_seconds?: number | null
          id?: string
          started_at?: string
          user_id?: string
        }
        Relationships: []
      }
      memory_audit_events: {
        Row: {
          action: string
          created_at: string | null
          id: string
          memory_id: string | null
          new_state: Json | null
          old_state: Json | null
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          action: string
          created_at?: string | null
          id?: string
          memory_id?: string | null
          new_state?: Json | null
          old_state?: Json | null
          tenant_id?: string
          user_id: string
        }
        Update: {
          action?: string
          created_at?: string | null
          id?: string
          memory_id?: string | null
          new_state?: Json | null
          old_state?: Json | null
          tenant_id?: string
          user_id?: string
        }
        Relationships: []
      }
      memory_compaction_snapshots: {
        Row: {
          created_at: string
          id: string
          memories_json: NonNullable<Json>
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: string
          memories_json: NonNullable<Json>
          tenant_id?: string
          user_id: string
        }
        Update: {
          created_at?: string
          id?: string
          memories_json?: NonNullable<Json>
          tenant_id?: string
          user_id?: string
        }
        Relationships: []
      }
      memory_consent_receipts: {
        Row: {
          consent_version: string
          created_at: string
          event_sequence: number
          granted: boolean
          id: string
          revoked_at: string | null
          source: string
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          consent_version: string
          created_at?: string
          event_sequence?: number
          granted?: boolean
          id?: string
          revoked_at?: string | null
          source?: string
          tenant_id?: string
          user_id: string
        }
        Update: {
          consent_version?: string
          created_at?: string
          event_sequence?: number
          granted?: boolean
          id?: string
          revoked_at?: string | null
          source?: string
          tenant_id?: string
          user_id?: string
        }
        Relationships: []
      }
      memory_deletion_receipts: {
        Row: {
          deleted_at: string
          error: string | null
          id: string
          status: string
          store_counts: NonNullable<Json>
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          deleted_at?: string
          error?: string | null
          id?: string
          status?: string
          store_counts?: NonNullable<Json>
          tenant_id?: string
          user_id: string
        }
        Update: {
          deleted_at?: string
          error?: string | null
          id?: string
          status?: string
          store_counts?: NonNullable<Json>
          tenant_id?: string
          user_id?: string
        }
        Relationships: []
      }
      memory_outbox: {
        Row: {
          attempts: number
          completed_steps: string[]
          consent_receipt_id: string | null
          created_at: string
          error: string | null
          id: string
          locked_at: string | null
          locked_by: string | null
          payload: NonNullable<Json>
          processed_at: string | null
          session_id: string
          status: string
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          attempts?: number
          completed_steps?: string[]
          consent_receipt_id?: string | null
          created_at?: string
          error?: string | null
          id?: string
          locked_at?: string | null
          locked_by?: string | null
          payload: NonNullable<Json>
          processed_at?: string | null
          session_id: string
          status?: string
          tenant_id?: string
          user_id: string
        }
        Update: {
          attempts?: number
          completed_steps?: string[]
          consent_receipt_id?: string | null
          created_at?: string
          error?: string | null
          id?: string
          locked_at?: string | null
          locked_by?: string | null
          payload?: NonNullable<Json>
          processed_at?: string | null
          session_id?: string
          status?: string
          tenant_id?: string
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "memory_outbox_consent_receipt_id_fkey"
            columns: ["consent_receipt_id"]
            isOneToOne: false
            referencedRelation: "memory_consent_receipts"
            referencedColumns: ["id"]
          },
        ]
      }
      message_citations: {
        Row: {
          created_at: string | null
          end_ms: number
          guru_id: string
          id: string
          message_id: string
          rights_status: string
          source_text_hash: string
          span_id: string | null
          speaker_verified: boolean
          start_ms: number
          verbatim_text: string
          video_id: string
          withdrawn_by_source: boolean
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          end_ms?: number
          guru_id: string
          id?: string
          message_id: string
          rights_status: string
          source_text_hash: string
          span_id?: string | null
          speaker_verified: boolean
          start_ms?: number
          verbatim_text: string
          video_id: string
          withdrawn_by_source?: boolean
        }
        Update: {
          created_at?: string | null
          end_ms?: number
          guru_id?: string
          id?: string
          message_id?: string
          rights_status?: string
          source_text_hash?: string
          span_id?: string | null
          speaker_verified?: boolean
          start_ms?: number
          verbatim_text?: string
          video_id?: string
          withdrawn_by_source?: boolean
        }
        Relationships: []
      }
      model_pricing: {
        Row: {
          currency: string | null
          input_per_1k: number | null
          model: string
          output_per_1k: number | null
        }
        ComputedFields: never
        Insert: {
          currency?: string | null
          input_per_1k?: number | null
          model: string
          output_per_1k?: number | null
        }
        Update: {
          currency?: string | null
          input_per_1k?: number | null
          model?: string
          output_per_1k?: number | null
        }
        Relationships: []
      }
      notes: {
        Row: {
          body: string
          created_at: string
          id: string
          is_favorite: boolean
          source_conversation_id: string | null
          source_message_id: string | null
          tags: string[]
          title: string
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          body?: string
          created_at?: string
          id?: string
          is_favorite?: boolean
          source_conversation_id?: string | null
          source_message_id?: string | null
          tags?: string[]
          title?: string
          updated_at?: string
          user_id: string
        }
        Update: {
          body?: string
          created_at?: string
          id?: string
          is_favorite?: boolean
          source_conversation_id?: string | null
          source_message_id?: string | null
          tags?: string[]
          title?: string
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      okf_review_queue: {
        Row: {
          entry_json: NonNullable<Json>
          guru_slug: string | null
          id: string
          reviewed_at: string | null
          reviewed_by: string | null
          reviewer_notes: string | null
          source_video_id: string | null
          source_video_title: string | null
          status: string | null
          submitted_at: string | null
        }
        ComputedFields: never
        Insert: {
          entry_json: NonNullable<Json>
          guru_slug?: string | null
          id?: string
          reviewed_at?: string | null
          reviewed_by?: string | null
          reviewer_notes?: string | null
          source_video_id?: string | null
          source_video_title?: string | null
          status?: string | null
          submitted_at?: string | null
        }
        Update: {
          entry_json?: NonNullable<Json>
          guru_slug?: string | null
          id?: string
          reviewed_at?: string | null
          reviewed_by?: string | null
          reviewer_notes?: string | null
          source_video_id?: string | null
          source_video_title?: string | null
          status?: string | null
          submitted_at?: string | null
        }
        Relationships: []
      }
      organization_memberships: {
        Row: {
          active: boolean
          created_at: string
          organization_id: string
          permissions: string[]
          user_id: string
        }
        ComputedFields: never
        Insert: {
          active?: boolean
          created_at?: string
          organization_id: string
          permissions?: string[]
          user_id: string
        }
        Update: {
          active?: boolean
          created_at?: string
          organization_id?: string
          permissions?: string[]
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "organization_memberships_organization_id_fkey"
            columns: ["organization_id"]
            isOneToOne: false
            referencedRelation: "organizations"
            referencedColumns: ["id"]
          },
        ]
      }
      organizations: {
        Row: {
          active: boolean
          created_at: string
          id: string
          name: string
          tenant_id: string | null
        }
        ComputedFields: never
        Insert: {
          active?: boolean
          created_at?: string
          id?: string
          name: string
          tenant_id?: never
        }
        Update: {
          active?: boolean
          created_at?: string
          id?: string
          name?: string
          tenant_id?: never
        }
        Relationships: []
      }
      pdf_orphan_deletions: {
        Row: {
          actor: string | null
          byte_size: number | null
          claimed_at: string
          deleted_at: string | null
          deleted_seq: number
          generation: number
          source_sha256: string
          state: string
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          actor?: string | null
          byte_size?: number | null
          claimed_at?: string
          deleted_at?: string | null
          deleted_seq: number
          generation?: number
          source_sha256: string
          state: string
          tenant_id: string
        }
        Update: {
          actor?: string | null
          byte_size?: number | null
          claimed_at?: string
          deleted_at?: string | null
          deleted_seq?: number
          generation?: number
          source_sha256?: string
          state?: string
          tenant_id?: string
        }
        Relationships: []
      }
      pdf_source_objects: {
        Row: {
          byte_size: number
          corpus_id: string
          created_at: string
          release_id: string
          source_sha256: string
          storage_key: string
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          byte_size: number
          corpus_id: string
          created_at?: string
          release_id: string
          source_sha256: string
          storage_key: string
          tenant_id: string
        }
        Update: {
          byte_size?: number
          corpus_id?: string
          created_at?: string
          release_id?: string
          source_sha256?: string
          storage_key?: string
          tenant_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "pdf_source_objects_release_id_fkey"
            columns: ["release_id"]
            isOneToOne: false
            referencedRelation: "source_releases"
            referencedColumns: ["id"]
          },
        ]
      }
      pending_extractions: {
        Row: {
          attempts: number
          consent_receipt_id: string | null
          conversation_id: string | null
          created_at: string | null
          id: string
          last_error: string | null
          locked_at: string | null
          locked_by: string | null
          message_id: string | null
          payload: NonNullable<Json>
          processed_at: string | null
          status: string
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          attempts?: number
          consent_receipt_id?: string | null
          conversation_id?: string | null
          created_at?: string | null
          id?: string
          last_error?: string | null
          locked_at?: string | null
          locked_by?: string | null
          message_id?: string | null
          payload?: NonNullable<Json>
          processed_at?: string | null
          status?: string
          tenant_id?: string
          user_id: string
        }
        Update: {
          attempts?: number
          consent_receipt_id?: string | null
          conversation_id?: string | null
          created_at?: string | null
          id?: string
          last_error?: string | null
          locked_at?: string | null
          locked_by?: string | null
          message_id?: string | null
          payload?: NonNullable<Json>
          processed_at?: string | null
          status?: string
          tenant_id?: string
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "pending_extractions_consent_receipt_id_fkey"
            columns: ["consent_receipt_id"]
            isOneToOne: false
            referencedRelation: "memory_consent_receipts"
            referencedColumns: ["id"]
          },
        ]
      }
      profiles: {
        Row: {
          avatar_url: string | null
          created_at: string | null
          display_name: string | null
          id: string
          last_active_at: string | null
          last_conversation_id: string | null
          last_device_id: string | null
          last_message_id: string | null
          preferred_language: string | null
          tts_enabled: boolean | null
        }
        ComputedFields: never
        Insert: {
          avatar_url?: string | null
          created_at?: string | null
          display_name?: string | null
          id: string
          last_active_at?: string | null
          last_conversation_id?: string | null
          last_device_id?: string | null
          last_message_id?: string | null
          preferred_language?: string | null
          tts_enabled?: boolean | null
        }
        Update: {
          avatar_url?: string | null
          created_at?: string | null
          display_name?: string | null
          id?: string
          last_active_at?: string | null
          last_conversation_id?: string | null
          last_device_id?: string | null
          last_message_id?: string | null
          preferred_language?: string | null
          tts_enabled?: boolean | null
        }
        Relationships: [
          {
            foreignKeyName: "profiles_last_conversation_id_fkey"
            columns: ["last_conversation_id"]
            isOneToOne: false
            referencedRelation: "conversations"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "profiles_last_message_id_fkey"
            columns: ["last_message_id"]
            isOneToOne: false
            referencedRelation: "chat_messages"
            referencedColumns: ["id"]
          },
        ]
      }
      prompt_versions: {
        Row: {
          active: boolean | null
          author: string | null
          content: string
          created_at: string | null
          created_by: string | null
          description: string | null
          id: string
          name: string
          version: string
        }
        ComputedFields: never
        Insert: {
          active?: boolean | null
          author?: string | null
          content: string
          created_at?: string | null
          created_by?: string | null
          description?: string | null
          id?: string
          name: string
          version: string
        }
        Update: {
          active?: boolean | null
          author?: string | null
          content?: string
          created_at?: string | null
          created_by?: string | null
          description?: string | null
          id?: string
          name?: string
          version?: string
        }
        Relationships: []
      }
      push_devices: {
        Row: {
          active: boolean
          created_at: string
          id: string
          platform: string
          token: string
          updated_at: string
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          active?: boolean
          created_at?: string
          id?: string
          platform: string
          token: string
          updated_at?: string
          user_id?: string | null
        }
        Update: {
          active?: boolean
          created_at?: string
          id?: string
          platform?: string
          token?: string
          updated_at?: string
          user_id?: string | null
        }
        Relationships: []
      }
      push_subscriptions: {
        Row: {
          auth: string
          created_at: string | null
          endpoint: string
          id: string
          p256dh: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          auth: string
          created_at?: string | null
          endpoint: string
          id?: string
          p256dh: string
          user_id: string
        }
        Update: {
          auth?: string
          created_at?: string | null
          endpoint?: string
          id?: string
          p256dh?: string
          user_id?: string
        }
        Relationships: []
      }
      query_clusters: {
        Row: {
          cluster_id: number | null
          cluster_label: string | null
          embedding: Json | null
          query_id: string
        }
        ComputedFields: never
        Insert: {
          cluster_id?: number | null
          cluster_label?: string | null
          embedding?: Json | null
          query_id: string
        }
        Update: {
          cluster_id?: number | null
          cluster_label?: string | null
          embedding?: Json | null
          query_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "query_clusters_query_id_fkey"
            columns: ["query_id"]
            isOneToOne: true
            referencedRelation: "chat_queries"
            referencedColumns: ["id"]
          },
        ]
      }
      research_collection_items: {
        Row: {
          added_at: string
          added_by: string
          collection_id: string
          evidence_id: string | null
          id: string
          kind: string
          project_id: string | null
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          added_at?: string
          added_by: string
          collection_id: string
          evidence_id?: string | null
          id?: string
          kind: string
          project_id?: string | null
          tenant_id: string
        }
        Update: {
          added_at?: string
          added_by?: string
          collection_id?: string
          evidence_id?: string | null
          id?: string
          kind?: string
          project_id?: string | null
          tenant_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "research_collection_items_collection_id_tenant_id_fkey"
            columns: ["collection_id", "tenant_id"]
            isOneToOne: false
            referencedRelation: "research_collections"
            referencedColumns: ["id", "tenant_id"]
          },
          {
            foreignKeyName: "research_collection_items_project_id_tenant_id_fkey"
            columns: ["project_id", "tenant_id"]
            isOneToOne: false
            referencedRelation: "editorial_projects"
            referencedColumns: ["id", "tenant_id"]
          },
        ]
      }
      research_collections: {
        Row: {
          created_at: string
          created_by: string
          description: string
          id: string
          name: string
          organization_id: string | null
          tenant_id: string
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          created_by: string
          description?: string
          id?: string
          name: string
          organization_id?: string | null
          tenant_id: string
          updated_at?: string
        }
        Update: {
          created_at?: string
          created_by?: string
          description?: string
          id?: string
          name?: string
          organization_id?: string | null
          tenant_id?: string
          updated_at?: string
        }
        Relationships: [
          {
            foreignKeyName: "research_collections_organization_id_fkey"
            columns: ["organization_id"]
            isOneToOne: false
            referencedRelation: "organizations"
            referencedColumns: ["id"]
          },
        ]
      }
      restore_fence_mirror_receipts: {
        Row: {
          deleted_at: string
          mirrored_at: string | null
          receipt_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          deleted_at: string
          mirrored_at?: string | null
          receipt_id: string
          user_id: string
        }
        Update: {
          deleted_at?: string
          mirrored_at?: string | null
          receipt_id?: string
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "restore_fence_mirror_receipts_receipt_id_fkey"
            columns: ["receipt_id"]
            isOneToOne: true
            referencedRelation: "memory_deletion_receipts"
            referencedColumns: ["id"]
          },
        ]
      }
      restore_replay_markers: {
        Row: {
          receipt_id: string
          verification: NonNullable<Json>
          verified_at: string
        }
        ComputedFields: never
        Insert: {
          receipt_id: string
          verification: NonNullable<Json>
          verified_at?: string
        }
        Update: {
          receipt_id?: string
          verification?: NonNullable<Json>
          verified_at?: string
        }
        Relationships: []
      }
      restore_serving_fence: {
        Row: {
          cleared_at: string | null
          fenced_at: string | null
          ledger_high_water: string | null
          ledger_last_receipt_at: string | null
          reason: string | null
          receipt_inventory_sha256: string | null
          singleton: boolean
          snapshot_watermark: string | null
          state: string
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          cleared_at?: string | null
          fenced_at?: string | null
          ledger_high_water?: string | null
          ledger_last_receipt_at?: string | null
          reason?: string | null
          receipt_inventory_sha256?: string | null
          singleton?: boolean
          snapshot_watermark?: string | null
          state: string
          updated_at?: string
        }
        Update: {
          cleared_at?: string | null
          fenced_at?: string | null
          ledger_high_water?: string | null
          ledger_last_receipt_at?: string | null
          reason?: string | null
          receipt_inventory_sha256?: string | null
          singleton?: boolean
          snapshot_watermark?: string | null
          state?: string
          updated_at?: string
        }
        Relationships: []
      }
      retention_events: {
        Row: {
          created_at: string
          event: string
          id: number
          props: Json | null
          user_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          event: string
          id?: never
          props?: Json | null
          user_id: string
        }
        Update: {
          created_at?: string
          event?: string
          id?: never
          props?: Json | null
          user_id?: string
        }
        Relationships: []
      }
      retrieval_events: {
        Row: {
          chunk_ids: string[] | null
          id: string
          query_id: string | null
          retrieval_hit: boolean | null
          scores: number[] | null
          source_docs: string[] | null
          tenant_id: string
          top_k: number | null
        }
        ComputedFields: never
        Insert: {
          chunk_ids?: string[] | null
          id?: string
          query_id?: string | null
          retrieval_hit?: boolean | null
          scores?: number[] | null
          source_docs?: string[] | null
          tenant_id?: string
          top_k?: number | null
        }
        Update: {
          chunk_ids?: string[] | null
          id?: string
          query_id?: string | null
          retrieval_hit?: boolean | null
          scores?: number[] | null
          source_docs?: string[] | null
          tenant_id?: string
          top_k?: number | null
        }
        Relationships: [
          {
            foreignKeyName: "retrieval_events_query_id_fkey"
            columns: ["query_id"]
            isOneToOne: false
            referencedRelation: "chat_queries"
            referencedColumns: ["id"]
          },
        ]
      }
      retrieval_feedback_signals: {
        Row: {
          created_at: string | null
          expires_at: string
          id: string
          point_id: string | null
          query_hash: string
          signal: string
          source_url: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          expires_at: string
          id?: string
          point_id?: string | null
          query_hash: string
          signal: string
          source_url: string
        }
        Update: {
          created_at?: string | null
          expires_at?: string
          id?: string
          point_id?: string | null
          query_hash?: string
          signal?: string
          source_url?: string
        }
        Relationships: []
      }
      router_decisions: {
        Row: {
          confidence: number
          created_at: string
          id: string
          method: string
          query_text: string
          shadow_tier: string | null
          tier: string
        }
        ComputedFields: never
        Insert: {
          confidence: number
          created_at?: string
          id: string
          method: string
          query_text: string
          shadow_tier?: string | null
          tier: string
        }
        Update: {
          confidence?: number
          created_at?: string
          id?: string
          method?: string
          query_text?: string
          shadow_tier?: string | null
          tier?: string
        }
        Relationships: []
      }
      safety_events: {
        Row: {
          created_at: string | null
          excerpt: string | null
          id: string
          query_id: string | null
          severity: string | null
          type: string | null
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          excerpt?: string | null
          id?: string
          query_id?: string | null
          severity?: string | null
          type?: string | null
        }
        Update: {
          created_at?: string | null
          excerpt?: string | null
          id?: string
          query_id?: string | null
          severity?: string | null
          type?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "safety_events_query_id_fkey"
            columns: ["query_id"]
            isOneToOne: false
            referencedRelation: "chat_queries"
            referencedColumns: ["id"]
          },
        ]
      }
      save_offers: {
        Row: {
          accepted: boolean
          applied_at: string | null
          expires_at: string | null
          id: string
          offer_type: string
          user_id: string | null
        }
        ComputedFields: never
        Insert: {
          accepted: boolean
          applied_at?: string | null
          expires_at?: string | null
          id?: string
          offer_type: string
          user_id?: string | null
        }
        Update: {
          accepted?: boolean
          applied_at?: string | null
          expires_at?: string | null
          id?: string
          offer_type?: string
          user_id?: string | null
        }
        Relationships: []
      }
      seeker_comprehension_signals: {
        Row: {
          concept_name: string
          confidence: number
          consent_receipt_id: string | null
          created_at: string
          evidence_id: string | null
          id: string
          signal_type: string
          strategy_used: string
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          concept_name: string
          confidence?: number
          consent_receipt_id?: string | null
          created_at?: string
          evidence_id?: string | null
          id?: string
          signal_type: string
          strategy_used?: string
          tenant_id?: string
          user_id: string
        }
        Update: {
          concept_name?: string
          confidence?: number
          consent_receipt_id?: string | null
          created_at?: string
          evidence_id?: string | null
          id?: string
          signal_type?: string
          strategy_used?: string
          tenant_id?: string
          user_id?: string
        }
        Relationships: [
          {
            foreignKeyName: "seeker_comprehension_signals_consent_receipt_id_fkey"
            columns: ["consent_receipt_id"]
            isOneToOne: false
            referencedRelation: "memory_consent_receipts"
            referencedColumns: ["id"]
          },
        ]
      }
      source_releases: {
        Row: {
          activated_at: string | null
          allowed_uses: NonNullable<Json>
          approved_at: string | null
          approved_by: string | null
          content_checksum: string
          corpus_id: string
          created_at: string
          expires_at: string | null
          id: string
          licensed_teacher_ids: string[] | null
          notes: string | null
          release_version: number
          review_due_at: string | null
          rights_basis: Json | null
          rights_basis_ref: string | null
          rights_holder: string | null
          rights_status: string
          source_identity: string
          source_url: string
          status: string
          tenant_id: string | null
          withdrawal_reason: string | null
          withdrawn_at: string | null
        }
        ComputedFields: never
        Insert: {
          activated_at?: string | null
          allowed_uses?: NonNullable<Json>
          approved_at?: string | null
          approved_by?: string | null
          content_checksum: string
          corpus_id: string
          created_at?: string
          expires_at?: string | null
          id?: string
          licensed_teacher_ids?: string[] | null
          notes?: string | null
          release_version: number
          review_due_at?: string | null
          rights_basis?: Json | null
          rights_basis_ref?: string | null
          rights_holder?: string | null
          rights_status?: string
          source_identity: string
          source_url: string
          status?: string
          tenant_id?: string | null
          withdrawal_reason?: string | null
          withdrawn_at?: string | null
        }
        Update: {
          activated_at?: string | null
          allowed_uses?: NonNullable<Json>
          approved_at?: string | null
          approved_by?: string | null
          content_checksum?: string
          corpus_id?: string
          created_at?: string
          expires_at?: string | null
          id?: string
          licensed_teacher_ids?: string[] | null
          notes?: string | null
          release_version?: number
          review_due_at?: string | null
          rights_basis?: Json | null
          rights_basis_ref?: string | null
          rights_holder?: string | null
          rights_status?: string
          source_identity?: string
          source_url?: string
          status?: string
          tenant_id?: string | null
          withdrawal_reason?: string | null
          withdrawn_at?: string | null
        }
        Relationships: []
      }
      staging_quality_queue: {
        Row: {
          content_hash: string | null
          content_preview: string
          created_at: string
          fail_reasons: string[]
          id: string
          quality_score: number
          reviewed_at: string | null
          reviewed_by: string | null
          reviewer_notes: string
          source_url: string
          status: string
        }
        ComputedFields: never
        Insert: {
          content_hash?: string | null
          content_preview: string
          created_at?: string
          fail_reasons: string[]
          id?: string
          quality_score: number
          reviewed_at?: string | null
          reviewed_by?: string | null
          reviewer_notes?: string
          source_url: string
          status?: string
        }
        Update: {
          content_hash?: string | null
          content_preview?: string
          created_at?: string
          fail_reasons?: string[]
          id?: string
          quality_score?: number
          reviewed_at?: string | null
          reviewed_by?: string | null
          reviewer_notes?: string
          source_url?: string
          status?: string
        }
        Relationships: []
      }
      study_notebook_items: {
        Row: {
          answer: string
          citations: Json | null
          created_at: string
          id: string
          notebook_id: string
          query: string
          source_episode_id: string | null
        }
        ComputedFields: never
        Insert: {
          answer: string
          citations?: Json | null
          created_at?: string
          id?: string
          notebook_id: string
          query: string
          source_episode_id?: string | null
        }
        Update: {
          answer?: string
          citations?: Json | null
          created_at?: string
          id?: string
          notebook_id?: string
          query?: string
          source_episode_id?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "study_notebook_items_notebook_id_fkey"
            columns: ["notebook_id"]
            isOneToOne: false
            referencedRelation: "study_notebooks"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "study_notebook_items_source_episode_id_fkey"
            columns: ["source_episode_id"]
            isOneToOne: false
            referencedRelation: "user_episodes"
            referencedColumns: ["id"]
          },
        ]
      }
      study_notebooks: {
        Row: {
          created_at: string
          id: string
          title: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: string
          title: string
          user_id: string
        }
        Update: {
          created_at?: string
          id?: string
          title?: string
          user_id?: string
        }
        Relationships: []
      }
      teacher_registry: {
        Row: {
          aliases: string[]
          confirming_review_choice: string
          created_at: string
          display_name: string
          status: string
          teacher_id: string
          tenant_id: string
        }
        ComputedFields: never
        Insert: {
          aliases?: string[]
          confirming_review_choice: string
          created_at?: string
          display_name: string
          status?: string
          teacher_id: string
          tenant_id: string
        }
        Update: {
          aliases?: string[]
          confirming_review_choice?: string
          created_at?: string
          display_name?: string
          status?: string
          teacher_id?: string
          tenant_id?: string
        }
        Relationships: []
      }
      telemetry_daily_rollups: {
        Row: {
          bucket_date: string
          distress_trigger_count: number
          error_count: number
          estimated_cost_usd: number
          faithfulness_count: number
          faithfulness_sum: number
          hallucination_count: number
          latency_count: number
          latency_sum_ms: number
          p50_latency_ms: number
          p95_latency_ms: number
          p99_latency_ms: number
          query_count: number
          refusal_count: number
          retrieval_hit_count: number
          tenant_id: string
          thumbs_down_count: number
          thumbs_up_count: number
          total_tokens_in: number
          total_tokens_out: number
          unique_seekers_estimate: number
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          bucket_date: string
          distress_trigger_count?: number
          error_count?: number
          estimated_cost_usd?: number
          faithfulness_count?: number
          faithfulness_sum?: number
          hallucination_count?: number
          latency_count?: number
          latency_sum_ms?: number
          p50_latency_ms?: number
          p95_latency_ms?: number
          p99_latency_ms?: number
          query_count?: number
          refusal_count?: number
          retrieval_hit_count?: number
          tenant_id?: string
          thumbs_down_count?: number
          thumbs_up_count?: number
          total_tokens_in?: number
          total_tokens_out?: number
          unique_seekers_estimate?: number
          updated_at?: string
        }
        Update: {
          bucket_date?: string
          distress_trigger_count?: number
          error_count?: number
          estimated_cost_usd?: number
          faithfulness_count?: number
          faithfulness_sum?: number
          hallucination_count?: number
          latency_count?: number
          latency_sum_ms?: number
          p50_latency_ms?: number
          p95_latency_ms?: number
          p99_latency_ms?: number
          query_count?: number
          refusal_count?: number
          retrieval_hit_count?: number
          tenant_id?: string
          thumbs_down_count?: number
          thumbs_up_count?: number
          total_tokens_in?: number
          total_tokens_out?: number
          unique_seekers_estimate?: number
          updated_at?: string
        }
        Relationships: []
      }
      telemetry_events: {
        Row: {
          created_at: string
          id: string
          last_message_id: string | null
          metric_type: string
          metric_value: number
          session_id: string | null
          tags: Json | null
          user_id: string | null
          user_message_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: string
          last_message_id?: string | null
          metric_type: string
          metric_value: number
          session_id?: string | null
          tags?: Json | null
          user_id?: string | null
          user_message_id: string
        }
        Update: {
          created_at?: string
          id?: string
          last_message_id?: string | null
          metric_type?: string
          metric_value?: number
          session_id?: string | null
          tags?: Json | null
          user_id?: string | null
          user_message_id?: string
        }
        Relationships: []
      }
      token_usage: {
        Row: {
          cost_usd: number
          created_at: string
          endpoint: string | null
          id: string
          model: string
          provider: string
          session_id: string
          tenant_id: string
          tokens_in: number
          tokens_out: number
          user_id: string
        }
        ComputedFields: never
        Insert: {
          cost_usd?: number
          created_at?: string
          endpoint?: string | null
          id?: string
          model?: string
          provider?: string
          session_id?: string
          tenant_id?: string
          tokens_in?: number
          tokens_out?: number
          user_id?: string
        }
        Update: {
          cost_usd?: number
          created_at?: string
          endpoint?: string | null
          id?: string
          model?: string
          provider?: string
          session_id?: string
          tenant_id?: string
          tokens_in?: number
          tokens_out?: number
          user_id?: string
        }
        Relationships: []
      }
      trace_spans: {
        Row: {
          attributes: Json | null
          created_at: string | null
          duration_ms: number | null
          id: string
          name: string
          parent_span_id: string | null
          query_id: string | null
          span_name: string | null
          start_ms: number | null
        }
        ComputedFields: never
        Insert: {
          attributes?: Json | null
          created_at?: string | null
          duration_ms?: number | null
          id?: string
          name: string
          parent_span_id?: string | null
          query_id?: string | null
          span_name?: string | null
          start_ms?: number | null
        }
        Update: {
          attributes?: Json | null
          created_at?: string | null
          duration_ms?: number | null
          id?: string
          name?: string
          parent_span_id?: string | null
          query_id?: string | null
          span_name?: string | null
          start_ms?: number | null
        }
        Relationships: [
          {
            foreignKeyName: "trace_spans_parent_span_id_fkey"
            columns: ["parent_span_id"]
            isOneToOne: false
            referencedRelation: "trace_spans"
            referencedColumns: ["id"]
          },
          {
            foreignKeyName: "trace_spans_query_id_fkey"
            columns: ["query_id"]
            isOneToOne: false
            referencedRelation: "chat_queries"
            referencedColumns: ["id"]
          },
        ]
      }
      trigger_events: {
        Row: {
          created_at: string | null
          id: string
          metadata: Json | null
          query_id: string | null
          trigger_name: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string | null
          id?: string
          metadata?: Json | null
          query_id?: string | null
          trigger_name: string
        }
        Update: {
          created_at?: string | null
          id?: string
          metadata?: Json | null
          query_id?: string | null
          trigger_name?: string
        }
        Relationships: [
          {
            foreignKeyName: "trigger_events_query_id_fkey"
            columns: ["query_id"]
            isOneToOne: false
            referencedRelation: "chat_queries"
            referencedColumns: ["id"]
          },
        ]
      }
      upcoming_events: {
        Row: {
          created_at: string
          created_by: string | null
          description: string | null
          ends_at: string | null
          id: string
          image_url: string | null
          link_url: string | null
          location: string | null
          media_path: string | null
          media_type: string | null
          media_url: string | null
          starts_at: string
          title: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          created_by?: string | null
          description?: string | null
          ends_at?: string | null
          id?: string
          image_url?: string | null
          link_url?: string | null
          location?: string | null
          media_path?: string | null
          media_type?: string | null
          media_url?: string | null
          starts_at: string
          title: string
        }
        Update: {
          created_at?: string
          created_by?: string | null
          description?: string | null
          ends_at?: string | null
          id?: string
          image_url?: string | null
          link_url?: string | null
          location?: string | null
          media_path?: string | null
          media_type?: string | null
          media_url?: string | null
          starts_at?: string
          title?: string
        }
        Relationships: []
      }
      user_brain_edges: {
        Row: {
          created_at: string
          dst: string
          id: string
          rel_cipher: string
          src: string
          user_id: string
          weight: number
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          dst: string
          id: string
          rel_cipher: string
          src: string
          user_id: string
          weight?: number
        }
        Update: {
          created_at?: string
          dst?: string
          id?: string
          rel_cipher?: string
          src?: string
          user_id?: string
          weight?: number
        }
        Relationships: [
          {
            foreignKeyName: "user_brain_edges_dst_fkey"
            columns: ["dst", "user_id"]
            isOneToOne: false
            referencedRelation: "user_brain_nodes"
            referencedColumns: ["id", "user_id"]
          },
          {
            foreignKeyName: "user_brain_edges_src_fkey"
            columns: ["src", "user_id"]
            isOneToOne: false
            referencedRelation: "user_brain_nodes"
            referencedColumns: ["id", "user_id"]
          },
        ]
      }
      user_brain_keys: {
        Row: {
          created_at: string
          kdf: Json | null
          rotated_at: string | null
          updated_at: string
          user_id: string
          version: number
          wrap_mode: string
          wrapped_dek: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          kdf?: Json | null
          rotated_at?: string | null
          updated_at?: string
          user_id: string
          version?: number
          wrap_mode?: string
          wrapped_dek: string
        }
        Update: {
          created_at?: string
          kdf?: Json | null
          rotated_at?: string | null
          updated_at?: string
          user_id?: string
          version?: number
          wrap_mode?: string
          wrapped_dek?: string
        }
        Relationships: []
      }
      user_brain_nodes: {
        Row: {
          access_count: number
          blind: string | null
          ciphertext: string
          confidence: number
          created_at: string
          decay: number
          id: string
          is_superseded: boolean
          kind: string
          superseded_by: string | null
          updated_at: string
          user_id: string
          valid_from: string
          valid_to: string | null
        }
        ComputedFields: never
        Insert: {
          access_count?: number
          blind?: string | null
          ciphertext: string
          confidence?: number
          created_at?: string
          decay?: number
          id: string
          is_superseded?: boolean
          kind: string
          superseded_by?: string | null
          updated_at?: string
          user_id: string
          valid_from?: string
          valid_to?: string | null
        }
        Update: {
          access_count?: number
          blind?: string | null
          ciphertext?: string
          confidence?: number
          created_at?: string
          decay?: number
          id?: string
          is_superseded?: boolean
          kind?: string
          superseded_by?: string | null
          updated_at?: string
          user_id?: string
          valid_from?: string
          valid_to?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "user_brain_nodes_superseded_by_fkey"
            columns: ["superseded_by"]
            isOneToOne: false
            referencedRelation: "user_brain_nodes"
            referencedColumns: ["id"]
          },
        ]
      }
      user_course_progress: {
        Row: {
          assigned_reason: string | null
          completed_at: string | null
          completed_lessons: string[]
          course_slug: string
          created_at: string
          current_lesson_index: number
          id: string
          started_at: string
          status: string
          trigger_signal: string | null
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          assigned_reason?: string | null
          completed_at?: string | null
          completed_lessons?: string[]
          course_slug: string
          created_at?: string
          current_lesson_index?: number
          id?: string
          started_at?: string
          status?: string
          trigger_signal?: string | null
          updated_at?: string
          user_id: string
        }
        Update: {
          assigned_reason?: string | null
          completed_at?: string | null
          completed_lessons?: string[]
          course_slug?: string
          created_at?: string
          current_lesson_index?: number
          id?: string
          started_at?: string
          status?: string
          trigger_signal?: string | null
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      user_episodes: {
        Row: {
          answer: string
          citations: Json | null
          created_at: string
          id: string
          intent: string | null
          query: string
          tenant_id: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          answer: string
          citations?: Json | null
          created_at?: string
          id?: string
          intent?: string | null
          query: string
          tenant_id?: string
          user_id: string
        }
        Update: {
          answer?: string
          citations?: Json | null
          created_at?: string
          id?: string
          intent?: string | null
          query?: string
          tenant_id?: string
          user_id?: string
        }
        Relationships: []
      }
      user_feedback: {
        Row: {
          accuracy: number | null
          comment: string | null
          created_at: string | null
          id: string
          rating: number | null
          response_id: string | null
        }
        ComputedFields: never
        Insert: {
          accuracy?: number | null
          comment?: string | null
          created_at?: string | null
          id?: string
          rating?: number | null
          response_id?: string | null
        }
        Update: {
          accuracy?: number | null
          comment?: string | null
          created_at?: string | null
          id?: string
          rating?: number | null
          response_id?: string | null
        }
        Relationships: [
          {
            foreignKeyName: "user_feedback_response_id_fkey"
            columns: ["response_id"]
            isOneToOne: false
            referencedRelation: "chat_responses"
            referencedColumns: ["id"]
          },
        ]
      }
      user_healing_progress: {
        Row: {
          completed_steps: NonNullable<Json>
          course_slug: string
          created_at: string | null
          current_step: number
          id: string
          last_accessed_at: string | null
          total_steps: number
          user_id: string
        }
        ComputedFields: never
        Insert: {
          completed_steps?: NonNullable<Json>
          course_slug: string
          created_at?: string | null
          current_step?: number
          id?: string
          last_accessed_at?: string | null
          total_steps?: number
          user_id: string
        }
        Update: {
          completed_steps?: NonNullable<Json>
          course_slug?: string
          created_at?: string | null
          current_step?: number
          id?: string
          last_accessed_at?: string | null
          total_steps?: number
          user_id?: string
        }
        Relationships: []
      }
      user_personas: {
        Row: {
          content: string
          id: string
          tenant_id: string
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          content: string
          id?: string
          tenant_id?: string
          updated_at?: string
          user_id: string
        }
        Update: {
          content?: string
          id?: string
          tenant_id?: string
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      user_profiles: {
        Row: {
          codemix_preference: boolean | null
          created_at: number
          favorite_teachings: string[] | null
          last_distress_assessment: Json | null
          preferred_language: string | null
          spiritual_level: string | null
          tenant_id: string
          topics_of_interest: string[] | null
          total_conversations: number | null
          total_meditations_completed: number | null
          updated_at: number
          user_id: string
        }
        ComputedFields: never
        Insert: {
          codemix_preference?: boolean | null
          created_at: number
          favorite_teachings?: string[] | null
          last_distress_assessment?: Json | null
          preferred_language?: string | null
          spiritual_level?: string | null
          tenant_id?: string
          topics_of_interest?: string[] | null
          total_conversations?: number | null
          total_meditations_completed?: number | null
          updated_at: number
          user_id: string
        }
        Update: {
          codemix_preference?: boolean | null
          created_at?: number
          favorite_teachings?: string[] | null
          last_distress_assessment?: Json | null
          preferred_language?: string | null
          spiritual_level?: string | null
          tenant_id?: string
          topics_of_interest?: string[] | null
          total_conversations?: number | null
          total_meditations_completed?: number | null
          updated_at?: number
          user_id?: string
        }
        Relationships: []
      }
      user_retention_cards: {
        Row: {
          answer: string
          created_at: string
          easiness_factor: number
          id: string
          interval_days: number
          next_review_at: string
          question: string
          repetitions: number
          source_id: string | null
          source_type: string
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          answer: string
          created_at?: string
          easiness_factor?: number
          id?: string
          interval_days?: number
          next_review_at?: string
          question: string
          repetitions?: number
          source_id?: string | null
          source_type: string
          updated_at?: string
          user_id: string
        }
        Update: {
          answer?: string
          created_at?: string
          easiness_factor?: number
          id?: string
          interval_days?: number
          next_review_at?: string
          question?: string
          repetitions?: number
          source_id?: string | null
          source_type?: string
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      user_roles: {
        Row: {
          id: string
          role: Database["public"]["Enums"]["app_role"]
          user_id: string
        }
        ComputedFields: never
        Insert: {
          id?: string
          role: Database["public"]["Enums"]["app_role"]
          user_id: string
        }
        Update: {
          id?: string
          role?: Database["public"]["Enums"]["app_role"]
          user_id?: string
        }
        Relationships: []
      }
      user_scene_blocks: {
        Row: {
          compressed_blocks: string
          ended_at: string | null
          id: string
          scene_type: string
          session_id: string | null
          started_at: string
          tenant_id: string
          turn_count: number
          turn_range: unknown
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          compressed_blocks: string
          ended_at?: string | null
          id?: string
          scene_type?: string
          session_id?: string | null
          started_at?: string
          tenant_id?: string
          turn_count?: number
          turn_range?: unknown
          updated_at?: string
          user_id: string
        }
        Update: {
          compressed_blocks?: string
          ended_at?: string | null
          id?: string
          scene_type?: string
          session_id?: string | null
          started_at?: string
          tenant_id?: string
          turn_count?: number
          turn_range?: unknown
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      user_skills: {
        Row: {
          created_at: string
          description: string
          id: string
          name: string
          practice_count: number
          proficiency: number
          source_atom_ids: string[] | null
          tenant_id: string
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          description?: string
          id?: string
          name: string
          practice_count?: number
          proficiency?: number
          source_atom_ids?: string[] | null
          tenant_id?: string
          updated_at?: string
          user_id: string
        }
        Update: {
          created_at?: string
          description?: string
          id?: string
          name?: string
          practice_count?: number
          proficiency?: number
          source_atom_ids?: string[] | null
          tenant_id?: string
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      user_streaks: {
        Row: {
          current_streak: number
          freezes_available: number
          last_active_date: string | null
          longest_streak: number
          total_practice_days: number
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          current_streak?: number
          freezes_available?: number
          last_active_date?: string | null
          longest_streak?: number
          total_practice_days?: number
          updated_at?: string
          user_id: string
        }
        Update: {
          current_streak?: number
          freezes_available?: number
          last_active_date?: string | null
          longest_streak?: number
          total_practice_days?: number
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      video_serving_decision_audit: {
        Row: {
          actor: string
          admin_approved: boolean | null
          created_at: string
          grade: string | null
          human_speaker_check: string | null
          id: string
          notes: string | null
          reason: string
          video_id: string
        }
        ComputedFields: never
        Insert: {
          actor: string
          admin_approved?: boolean | null
          created_at?: string
          grade?: string | null
          human_speaker_check?: string | null
          id?: string
          notes?: string | null
          reason?: string
          video_id: string
        }
        Update: {
          actor?: string
          admin_approved?: boolean | null
          created_at?: string
          grade?: string | null
          human_speaker_check?: string | null
          id?: string
          notes?: string | null
          reason?: string
          video_id?: string
        }
        Relationships: []
      }
      video_serving_decisions: {
        Row: {
          admin_approved: boolean | null
          grade: string | null
          human_speaker_check: string | null
          notes: string | null
          reason: string
          updated_at: string
          updated_by: string
          video_id: string
        }
        ComputedFields: never
        Insert: {
          admin_approved?: boolean | null
          grade?: string | null
          human_speaker_check?: string | null
          notes?: string | null
          reason?: string
          updated_at?: string
          updated_by?: string
          video_id: string
        }
        Update: {
          admin_approved?: boolean | null
          grade?: string | null
          human_speaker_check?: string | null
          notes?: string | null
          reason?: string
          updated_at?: string
          updated_by?: string
          video_id?: string
        }
        Relationships: []
      }
      waitlist_entries: {
        Row: {
          consent_to_contact: boolean
          consented_at: string
          email: string
          email_key: string | null
          id: string
          name: string | null
          source: string | null
          unsubscribe_token: string
          updated_at: string
        }
        ComputedFields: never
        Insert: {
          consent_to_contact?: boolean
          consented_at?: string
          email: string
          email_key?: never
          id?: string
          name?: string | null
          source?: string | null
          unsubscribe_token?: string
          updated_at?: string
        }
        Update: {
          consent_to_contact?: boolean
          consented_at?: string
          email?: string
          email_key?: never
          id?: string
          name?: string | null
          source?: string | null
          unsubscribe_token?: string
          updated_at?: string
        }
        Relationships: []
      }
      whatsapp_account_links: {
        Row: {
          created_at: string
          id: string
          linked_at: string
          memory_write_consent: boolean
          phone_number_encrypted: string | null
          phone_number_hash: string
          phone_number_masked: string
          revoked_at: string | null
          status: string
          sync_history_consent: boolean
          tenant_id: string
          updated_at: string
          user_id: string
        }
        ComputedFields: never
        Insert: {
          created_at?: string
          id?: string
          linked_at?: string
          memory_write_consent?: boolean
          phone_number_encrypted?: string | null
          phone_number_hash: string
          phone_number_masked: string
          revoked_at?: string | null
          status?: string
          sync_history_consent?: boolean
          tenant_id?: string
          updated_at?: string
          user_id: string
        }
        Update: {
          created_at?: string
          id?: string
          linked_at?: string
          memory_write_consent?: boolean
          phone_number_encrypted?: string | null
          phone_number_hash?: string
          phone_number_masked?: string
          revoked_at?: string | null
          status?: string
          sync_history_consent?: boolean
          tenant_id?: string
          updated_at?: string
          user_id?: string
        }
        Relationships: []
      }
      whatsapp_link_challenges: {
        Row: {
          challenge_token_hash: string
          confirmed_web_user_id: string | null
          confirmed_whatsapp: boolean
          consumed_at: string | null
          created_at: string
          expires_at: string
          id: string
          phone_number_hash: string
          phone_number_masked: string
          phone_number_raw: string
        }
        ComputedFields: never
        Insert: {
          challenge_token_hash: string
          confirmed_web_user_id?: string | null
          confirmed_whatsapp?: boolean
          consumed_at?: string | null
          created_at?: string
          expires_at: string
          id?: string
          phone_number_hash: string
          phone_number_masked: string
          phone_number_raw: string
        }
        Update: {
          challenge_token_hash?: string
          confirmed_web_user_id?: string | null
          confirmed_whatsapp?: boolean
          consumed_at?: string | null
          created_at?: string
          expires_at?: string
          id?: string
          phone_number_hash?: string
          phone_number_masked?: string
          phone_number_raw?: string
        }
        Relationships: []
      }
    }
    Views: {
      v_chat_queries_by_assistant: {
        Row: {
          assistant_slug: string | null
          avg_completion_tokens: number | null
          avg_latency_ms: number | null
          avg_prompt_tokens: number | null
          last_query_at: string | null
          query_count: number | null
        }
        ComputedFields: never
        Relationships: []
      }
      v_meditation_heatmap: {
        Row: {
          day: string | null
          seconds: number | null
          sessions: number | null
          user_id: string | null
        }
        ComputedFields: never
        Relationships: []
      }
    }
    Functions: {
      activate_source_release: {
        Args: { p_release_id: string }
        Returns: {
          activated_at: string | null
          allowed_uses: NonNullable<Json>
          approved_at: string | null
          approved_by: string | null
          content_checksum: string
          corpus_id: string
          created_at: string
          expires_at: string | null
          id: string
          licensed_teacher_ids: string[] | null
          notes: string | null
          release_version: number
          review_due_at: string | null
          rights_basis: Json | null
          rights_basis_ref: string | null
          rights_holder: string | null
          rights_status: string
          source_identity: string
          source_url: string
          status: string
          tenant_id: string | null
          withdrawal_reason: string | null
          withdrawn_at: string | null
        }
        SetofOptions: {
          from: "*"
          to: "source_releases"
          isOneToOne: true
          isSetofReturn: false
        }
      }
      append_healing_step: {
        Args: {
          p_course_slug: string
          p_step_id: string
          p_total_steps: number
          p_user_id: string
        }
        Returns: {
          completed_steps: Json
          current_step: number
          total_steps: number
        }[]
      }
      approve_source_release: {
        Args: { p_approved_by: string; p_release_id: string }
        Returns: {
          activated_at: string | null
          allowed_uses: NonNullable<Json>
          approved_at: string | null
          approved_by: string | null
          content_checksum: string
          corpus_id: string
          created_at: string
          expires_at: string | null
          id: string
          licensed_teacher_ids: string[] | null
          notes: string | null
          release_version: number
          review_due_at: string | null
          rights_basis: Json | null
          rights_basis_ref: string | null
          rights_holder: string | null
          rights_status: string
          source_identity: string
          source_url: string
          status: string
          tenant_id: string | null
          withdrawal_reason: string | null
          withdrawn_at: string | null
        }
        SetofOptions: {
          from: "*"
          to: "source_releases"
          isOneToOne: true
          isSetofReturn: false
        }
      }
      begin_pdf_upload: {
        Args: { p_source_sha256: string; p_tenant_id: string }
        Returns: number
      }
      brain_touch: { Args: { p_id: string }; Returns: undefined }
      cancel_editorial_render: {
        Args: {
          p_actor: string
          p_job: string
          p_project: string
          p_tenant: string
        }
        Returns: boolean
      }
      claim_editorial_render: {
        Args: Record<PropertyKey, never>
        Returns: {
          artifact_sha256: string | null
          artifact_token: string | null
          asset_sha256: string
          attempts: number
          caption_cue_count: number | null
          caption_sha256: string | null
          caption_status: string | null
          corpus_id: string
          created_at: string
          delivery_token: string | null
          evidence_id: string | null
          failure_code: string | null
          id: string
          job_kind: string
          lease_until: string | null
          next_attempt_at: string
          project_id: string
          requested_by: string
          script_id: string
          segment_count: number
          sequence_digest: string | null
          stage: string
          state: string
          tenant_id: string
        }[]
        SetofOptions: {
          from: "*"
          to: "editorial_media_jobs"
          isOneToOne: false
          isSetofReturn: true
        }
      }
      claim_evidence_delivery: {
        Args: { p_lease_seconds?: number; p_store: string }
        Returns: {
          created_at: string
          delivery_token: string | null
          event_type: string
          evidence_id: string | null
          id: number
          last_error: string | null
          lease_until: string | null
          payload: NonNullable<Json>
          processed_at: string | null
          release_id: string | null
          retry_count: number
          source_id: string
          status: string
          target_store: string
        }[]
        SetofOptions: {
          from: "*"
          to: "corpus_sync_outbox"
          isOneToOne: false
          isSetofReturn: true
        }
      }
      claim_launch_confirmations: {
        Args: { p_email?: string; p_limit?: number }
        Returns: {
          attempts: number
          email: string
          subscriber_id: string
          unsubscribe_token: string
        }[]
      }
      claim_memory_outbox: {
        Args: { p_limit?: number; p_worker_id: string }
        Returns: {
          attempts: number
          completed_steps: string[]
          consent_receipt_id: string | null
          created_at: string
          error: string | null
          id: string
          locked_at: string | null
          locked_by: string | null
          payload: NonNullable<Json>
          processed_at: string | null
          session_id: string
          status: string
          tenant_id: string
          user_id: string
        }[]
        SetofOptions: {
          from: "*"
          to: "memory_outbox"
          isOneToOne: false
          isSetofReturn: true
        }
      }
      claim_pdf_orphan_deletion: {
        Args: { p_source_sha256: string; p_tenant_id: string }
        Returns: string
      }
      claim_pending_extractions: {
        Args: { p_limit?: number; p_worker_id: string }
        Returns: {
          attempts: number
          consent_receipt_id: string | null
          conversation_id: string | null
          created_at: string | null
          id: string
          last_error: string | null
          locked_at: string | null
          locked_by: string | null
          message_id: string | null
          payload: NonNullable<Json>
          processed_at: string | null
          status: string
          tenant_id: string
          user_id: string
        }[]
        SetofOptions: {
          from: "*"
          to: "pending_extractions"
          isOneToOne: false
          isSetofReturn: true
        }
      }
      commit_editorial_project: {
        Args: {
          p_corpus_id: string
          p_entry: Json
          p_expected_updated_at: string
          p_snapshot: Json
        }
        Returns: undefined
      }
      complete_evidence_delivery: {
        Args: { p_id: number; p_token: string }
        Returns: boolean
      }
      conversation_request_tenant: {
        Args: Record<PropertyKey, never>
        Returns: string
      }
      create_compaction_snapshot: {
        Args: { p_memories_json: Json; p_tenant_id: string; p_user_id: string }
        Returns: undefined
      }
      demote_admin_by_id: { Args: { _user_id: string }; Returns: Json }
      editorial_media_job_retention_state: {
        Args: { p_job_ids: string[] }
        Returns: Json
      }
      enqueue_editorial_render: {
        Args: {
          p_actor: string
          p_corpus: string
          p_evidence: string
          p_project: string
          p_script: string
          p_tenant: string
        }
        Returns: {
          artifact_sha256: string | null
          artifact_token: string | null
          asset_sha256: string
          attempts: number
          caption_cue_count: number | null
          caption_sha256: string | null
          caption_status: string | null
          corpus_id: string
          created_at: string
          delivery_token: string | null
          evidence_id: string | null
          failure_code: string | null
          id: string
          job_kind: string
          lease_until: string | null
          next_attempt_at: string
          project_id: string
          requested_by: string
          script_id: string
          segment_count: number
          sequence_digest: string | null
          stage: string
          state: string
          tenant_id: string
        }
        SetofOptions: {
          from: "*"
          to: "editorial_media_jobs"
          isOneToOne: true
          isSetofReturn: false
        }
      }
      enqueue_editorial_render_sequence: {
        Args: {
          p_actor: string
          p_corpus: string
          p_project: string
          p_script: string
          p_segments: Json
          p_tenant: string
        }
        Returns: Json
      }
      enqueue_evidence_delivery_successor: {
        Args: { p_actor?: string; p_dead_id: number }
        Returns: {
          created_at: string
          delivery_token: string | null
          event_type: string
          evidence_id: string | null
          id: number
          last_error: string | null
          lease_until: string | null
          payload: NonNullable<Json>
          processed_at: string | null
          release_id: string | null
          retry_count: number
          source_id: string
          status: string
          target_store: string
        }[]
        SetofOptions: {
          from: "*"
          to: "corpus_sync_outbox"
          isOneToOne: false
          isSetofReturn: true
        }
      }
      ensure_profile_and_role: {
        Args: Record<PropertyKey, never>
        Returns: Json
      }
      erase_launch_subscription: { Args: { p_email: string }; Returns: string }
      erase_launch_subscription_with_token: {
        Args: { p_email: string; p_token: string }
        Returns: string
      }
      evidence_enqueue: {
        Args: { p_event: string; p_evidence: string; p_release: string }
        Returns: undefined
      }
      export_own_account_roles: {
        Args: Record<PropertyKey, never>
        Returns: {
          role: Database["public"]["Enums"]["app_role"]
        }[]
      }
      fail_evidence_delivery: {
        Args: { p_error: string; p_id: number; p_token: string }
        Returns: boolean
      }
      finish_editorial_render: {
        Args: {
          p_artifact_sha: string
          p_caption_cue_count?: number
          p_caption_sha?: string
          p_caption_status?: string
          p_failure: string
          p_job: string
          p_token: string
        }
        Returns: boolean
      }
      has_active_memory_consent: {
        Args: { p_tenant_id: string; p_user_id: string }
        Returns: boolean
      }
      has_role: {
        Args: {
          _role: Database["public"]["Enums"]["app_role"]
          _user_id: string
        }
        Returns: boolean
      }
      launch_client_key: { Args: Record<PropertyKey, never>; Returns: string }
      launch_throttle_hit: {
        Args: { p_bucket: string; p_limit: number }
        Returns: undefined
      }
      list_admins: {
        Args: Record<PropertyKey, never>
        Returns: {
          created_at: string
          email: string
          id: string
        }[]
      }
      list_user_organizations: {
        Args: { p_user_id: string }
        Returns: {
          organizations: Json
        }[]
      }
      mark_pdf_orphan_deleted: {
        Args: {
          p_actor: string
          p_byte_size: number
          p_generation: number
          p_source_sha256: string
          p_tenant_id: string
        }
        Returns: boolean
      }
      match_user_memories: {
        Args: { p_k: number; p_min_sim: number; p_query_embedding: string }
        Returns: {
          content: string
          id: string
          similarity: number
        }[]
      }
      match_user_memories_by_user: {
        Args: {
          p_k: number
          p_min_sim: number
          p_query_embedding: string
          p_tenant_id: string
          p_user_id: string
        }
        Returns: {
          content: string
          id: string
          similarity: number
        }[]
      }
      normalize_teacher_code: { Args: { p_value: string }; Returns: string }
      pdf_orphan_fence_version: {
        Args: Record<PropertyKey, never>
        Returns: number
      }
      personal_data_serving_allowed: {
        Args: Record<PropertyKey, never>
        Returns: boolean
      }
      promote_admin_by_email: { Args: { _email: string }; Returns: Json }
      purge_expired_launch_subscribers: {
        Args: { p_months?: number }
        Returns: number
      }
      queue_existing_launch_confirmation: {
        Args: { p_email: string }
        Returns: undefined
      }
      read_evidence_graph_projection: {
        Args: { p_id: number; p_token: string }
        Returns: Json
      }
      read_evidence_okf_projection: {
        Args: { p_id: number; p_token: string }
        Returns: Json
      }
      read_evidence_qdrant_projection: {
        Args: { p_id: number; p_token: string }
        Returns: Json
      }
      record_practice: {
        Args: { p_practice_date?: string; p_user_id: string }
        Returns: {
          current_streak: number
          freezes_available: number
          last_active_date: string
          longest_streak: number
          milestone_reached: boolean
          total_practice_days: number
        }[]
      }
      redeem_whatsapp_link: {
        Args: { p_tenant_id: string; p_token_hash: string; p_user_id: string }
        Returns: {
          created_at: string
          id: string
          linked_at: string
          memory_write_consent: boolean
          phone_number_encrypted: string | null
          phone_number_hash: string
          phone_number_masked: string
          revoked_at: string | null
          status: string
          sync_history_consent: boolean
          tenant_id: string
          updated_at: string
          user_id: string
        }[]
        SetofOptions: {
          from: "*"
          to: "whatsapp_account_links"
          isOneToOne: false
          isSetofReturn: true
        }
      }
      regenerate_summaries: {
        Args: { p_tenant_id: string; p_user_id: string }
        Returns: number
      }
      register_evidence_document: {
        Args: {
          p_corpus_id: string
          p_ranges: Json
          p_source_id: string
          p_source_identity: string
          p_source_url: string
          p_tags: string[]
          p_tenant_id: string
          p_text: string
          p_title: string
        }
        Returns: string
      }
      register_evidence_source: {
        Args: {
          p_checksum: string
          p_corpus_id: string
          p_source_identity: string
          p_source_url: string
          p_spans: Json
          p_tenant_id: string
        }
        Returns: string
      }
      register_evidence_spans: {
        Args: {
          p_checksum: string
          p_release_id: string
          p_spans: Json
          p_tenant_id: string
        }
        Returns: undefined
      }
      register_evidence_timed_source: {
        Args: {
          p_checksum: string
          p_corpus_id: string
          p_source_identity: string
          p_source_url: string
          p_spans: Json
          p_tenant_id: string
        }
        Returns: string
      }
      register_pdf_source: {
        Args: {
          p_byte_size: number
          p_corpus_id: string
          p_source_sha256: string
          p_spans: Json
          p_storage_key: string
          p_tenant_id: string
          p_upload_lease?: number
        }
        Returns: string
      }
      register_source_release: {
        Args: {
          p_content_checksum: string
          p_corpus_id: string
          p_notes?: string
          p_source_identity: string
          p_source_url: string
        }
        Returns: {
          activated_at: string | null
          allowed_uses: NonNullable<Json>
          approved_at: string | null
          approved_by: string | null
          content_checksum: string
          corpus_id: string
          created_at: string
          expires_at: string | null
          id: string
          licensed_teacher_ids: string[] | null
          notes: string | null
          release_version: number
          review_due_at: string | null
          rights_basis: Json | null
          rights_basis_ref: string | null
          rights_holder: string | null
          rights_status: string
          source_identity: string
          source_url: string
          status: string
          tenant_id: string | null
          withdrawal_reason: string | null
          withdrawn_at: string | null
        }
        SetofOptions: {
          from: "*"
          to: "source_releases"
          isOneToOne: true
          isSetofReturn: false
        }
      }
      reject_source_release: {
        Args: { p_release_id: string }
        Returns: {
          activated_at: string | null
          allowed_uses: NonNullable<Json>
          approved_at: string | null
          approved_by: string | null
          content_checksum: string
          corpus_id: string
          created_at: string
          expires_at: string | null
          id: string
          licensed_teacher_ids: string[] | null
          notes: string | null
          release_version: number
          review_due_at: string | null
          rights_basis: Json | null
          rights_basis_ref: string | null
          rights_holder: string | null
          rights_status: string
          source_identity: string
          source_url: string
          status: string
          tenant_id: string | null
          withdrawal_reason: string | null
          withdrawn_at: string | null
        }
        SetofOptions: {
          from: "*"
          to: "source_releases"
          isOneToOne: true
          isSetofReturn: false
        }
      }
      release_pdf_orphan_claim: {
        Args: {
          p_generation: number
          p_source_sha256: string
          p_tenant_id: string
        }
        Returns: boolean
      }
      release_pdf_orphan_tombstone: {
        Args: {
          p_min_age_seconds: number
          p_source_sha256: string
          p_tenant_id: string
        }
        Returns: boolean
      }
      requeue_evidence_delivery: { Args: { p_id: number }; Returns: boolean }
      resolve_active_evidence: {
        Args: { p_corpus_id: string; p_ids: string[]; p_tenant_id: string }
        Returns: Json[]
      }
      resolve_editorial_caption_cues: {
        Args: {
          p_ev_end_ms: number
          p_ev_start_ms: number
          p_original_text: string
          p_provenance: Json
        }
        Returns: Json
      }
      resolve_editorial_render_input: {
        Args: {
          p_corpus: string
          p_evidence: string
          p_project: string
          p_script: string
          p_tenant: string
          p_use: string
        }
        Returns: Json
      }
      resolve_editorial_render_sequence: {
        Args: {
          p_corpus: string
          p_project: string
          p_script: string
          p_segments: Json
          p_tenant: string
          p_use: string
        }
        Returns: Json
      }
      resolve_organization_access: {
        Args: { p_organization_id: string; p_user_id: string }
        Returns: {
          permissions: string[]
          tenant_id: string
        }[]
      }
      search_evidence_okf_projection: {
        Args: {
          p_corpus_id: string
          p_embedding_model?: string
          p_floor: number
          p_limit: number
          p_teacher_id: string
          p_tenant_id: string
          p_vector: number[]
        }
        Returns: Json[]
      }
      seed_admin_demo: { Args: Record<PropertyKey, never>; Returns: Json }
      set_editorial_render_stage: {
        Args: { p_job: string; p_stage: string; p_token: string }
        Returns: boolean
      }
      stage_whatsapp_link: {
        Args: { p_token_hash: string; p_user_id: string }
        Returns: {
          phone_number_masked: string
        }[]
      }
      subscribe_launch_updates: {
        Args: { p_consent: boolean; p_email: string; p_source: string }
        Returns: string
      }
      supersede_evidence_delivery: {
        Args: {
          p_actor: string
          p_dead_id: number
          p_reason: string
          p_successor_id: number
        }
        Returns: boolean
      }
      sync_whatsapp_turn: {
        Args: {
          p_answer: string
          p_link_id: string
          p_question: string
          p_user_id: string
        }
        Returns: boolean
      }
      upsert_canonical_memory: {
        Args: {
          p_confidence: number
          p_extraction_method: string
          p_fact_key: string
          p_importance: number
          p_memory_type: string
          p_metadata?: Json
          p_normalized_statement: string
          p_sensitivity: string
          p_source_conversation_id: string
          p_source_turn_index: number
          p_statement: string
          p_tenant_id: string
          p_user_id: string
        }
        Returns: string
      }
      validate_first_person_speaker_provenance: {
        Args: { p_provenance: Json }
        Returns: undefined
      }
      whoami_diagnostics: { Args: Record<PropertyKey, never>; Returns: Json }
      withdraw_evidence_release: {
        Args: { p_reason: string; p_release_id: string }
        Returns: undefined
      }
      write_evidence_okf_projection: {
        Args: { p_id: number; p_notes: Json; p_token: string }
        Returns: boolean
      }
    }
    Enums: {
      app_role: "admin" | "user"
      assistant_visibility: "public" | "link" | "private"
    }
    CompositeTypes: {
      [_ in never]: never
    }
  }
}

type DatabaseWithoutInternals = Omit<Database, "__InternalSupabase">

type DefaultSchema = DatabaseWithoutInternals[Extract<keyof Database, "public">]

export type Tables<
  DefaultSchemaTableNameOrOptions extends
    | keyof (DefaultSchema["Tables"] & DefaultSchema["Views"])
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends (DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof (DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"] &
        DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Views"])
    : never) = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? (DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"] &
      DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Views"])[TableName] extends {
      Row: infer R
    }
    ? R
    : never
  : DefaultSchemaTableNameOrOptions extends keyof (DefaultSchema["Tables"] &
        DefaultSchema["Views"])
    ? (DefaultSchema["Tables"] &
        DefaultSchema["Views"])[DefaultSchemaTableNameOrOptions] extends {
        Row: infer R
      }
      ? R
      : never
    : never

export type TablesInsert<
  DefaultSchemaTableNameOrOptions extends
    | keyof DefaultSchema["Tables"]
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends (DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"]
    : never) = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"][TableName] extends {
      Insert: infer I
    }
    ? I
    : never
  : DefaultSchemaTableNameOrOptions extends keyof DefaultSchema["Tables"]
    ? DefaultSchema["Tables"][DefaultSchemaTableNameOrOptions] extends {
        Insert: infer I
      }
      ? I
      : never
    : never

export type TablesUpdate<
  DefaultSchemaTableNameOrOptions extends
    | keyof DefaultSchema["Tables"]
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends (DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"]
    : never) = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"][TableName] extends {
      Update: infer U
    }
    ? U
    : never
  : DefaultSchemaTableNameOrOptions extends keyof DefaultSchema["Tables"]
    ? DefaultSchema["Tables"][DefaultSchemaTableNameOrOptions] extends {
        Update: infer U
      }
      ? U
      : never
    : never

export type Enums<
  DefaultSchemaEnumNameOrOptions extends
    | keyof DefaultSchema["Enums"]
    | { schema: keyof DatabaseWithoutInternals },
  EnumName extends (DefaultSchemaEnumNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaEnumNameOrOptions["schema"]]["Enums"]
    : never) = never,
> = DefaultSchemaEnumNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaEnumNameOrOptions["schema"]]["Enums"][EnumName]
  : DefaultSchemaEnumNameOrOptions extends keyof DefaultSchema["Enums"]
    ? DefaultSchema["Enums"][DefaultSchemaEnumNameOrOptions]
    : never

export type CompositeTypes<
  PublicCompositeTypeNameOrOptions extends
    | keyof DefaultSchema["CompositeTypes"]
    | { schema: keyof DatabaseWithoutInternals },
  CompositeTypeName extends (PublicCompositeTypeNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[PublicCompositeTypeNameOrOptions["schema"]]["CompositeTypes"]
    : never) = never,
> = PublicCompositeTypeNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[PublicCompositeTypeNameOrOptions["schema"]]["CompositeTypes"][CompositeTypeName]
  : PublicCompositeTypeNameOrOptions extends keyof DefaultSchema["CompositeTypes"]
    ? DefaultSchema["CompositeTypes"][PublicCompositeTypeNameOrOptions]
    : never

export const Constants = {
  public: {
    Enums: {
      app_role: ["admin", "user"],
      assistant_visibility: ["public", "link", "private"],
    },
  },
} as const
