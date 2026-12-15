/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

  /* Check the final state while the records and locals are still live.
     Proc_8 also writes cells missing from the diagnostic printout. */
  static const Arr_1_Dim expected_1 = {[8] = 7, [9] = 7, [38] = 8};
  static const Arr_2_Dim expected_2 = {
      [8] = {[7] = NUMBER_OF_RUNS + 10, [8] = 8, [9] = 8},
      [28] = {[8] = 7},
  };
  if (Number_Of_Runs != NUMBER_OF_RUNS || Run_Index != NUMBER_OF_RUNS + 1 ||
      Int_Glob != 5 || Bool_Glob != 1 || Ch_1_Glob != 'A' || Ch_2_Glob != 'B' ||
      verify(50, Arr_1_Glob, expected_1))
    return 1;
  for (int row = 0; row < 50; ++row)
    if (verify(50, Arr_2_Glob[row], expected_2[row]))
      return 1;

  if (!Ptr_Glob || !Next_Ptr_Glob || Ptr_Glob == Next_Ptr_Glob ||
      Ptr_Glob->Ptr_Comp != Next_Ptr_Glob || Next_Ptr_Glob->Ptr_Comp != Next_Ptr_Glob ||
      Ptr_Glob->Discr != Ident_1 || Next_Ptr_Glob->Discr != Ident_1 ||
      Ptr_Glob->variant.var_1.Enum_Comp != Ident_3 ||
      Next_Ptr_Glob->variant.var_1.Enum_Comp != Ident_2 ||
      Ptr_Glob->variant.var_1.Int_Comp != 17 || Next_Ptr_Glob->variant.var_1.Int_Comp != 18 ||
      memcmp(Ptr_Glob->variant.var_1.Str_Comp, "DHRYSTONE PROGRAM, SOME STRING", sizeof(Str_30)) ||
      memcmp(Next_Ptr_Glob->variant.var_1.Str_Comp, "DHRYSTONE PROGRAM, SOME STRING", sizeof(Str_30)))
    return 1;

  if (Int_1_Loc != 5 || Int_2_Loc != 13 || Int_3_Loc != 7 ||
      Enum_Loc != Ident_2 || Ch_Index != 'C' ||
      memcmp(Str_1_Loc, "DHRYSTONE PROGRAM, 1'ST STRING", sizeof(Str_30)) ||
      memcmp(Str_2_Loc, "DHRYSTONE PROGRAM, 2'ND STRING", sizeof(Str_30)))
    return 1;
